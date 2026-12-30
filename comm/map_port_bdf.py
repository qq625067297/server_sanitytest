#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Map Switch diagnostics Port <-> Host PCI BDF (adapted from lt_loop_mix_stress).

Match rule (same as stress SwitchPortMap):
  diagnostics Prim/Sec bus == PCI bridge PRIMARY/SECONDARY_BUS -> Port BDF;
  devices on Secondary bus = downstream EPs.

IMPORTANT: diagnostics CLI is NOT concurrency-safe. Port detail queries must
run sequentially; parallel invocations mix Prim/Sec and map every port to one BDF.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

_DIAG_LOCK = threading.Lock()


def _run(cmd, cwd=None, timeout=120.0, serialize=True):
    """Run a command. diagnostics invocations must be serialized (serialize=True)."""
    def _do():
        p = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        out = (p.stdout or "") + (("\n" + p.stderr) if p.stderr else "")
        if p.returncode != 0 and not out.strip():
            raise RuntimeError("cmd failed rc=%s: %s" % (p.returncode, " ".join(cmd)))
        return out

    is_diag = bool(cmd) and "diagnostics" in os.path.basename(str(cmd[0]))
    if serialize and is_diag:
        with _DIAG_LOCK:
            return _do()
    return _do()


def _norm_bus_hex(v):
    v = (v or "").strip().lower().replace("0x", "")
    if not v or v == "-":
        return ""
    return "%02x" % int(v, 16)


def normalize_bdf(bdf):
    s = (bdf or "").strip().lower()
    if not s:
        return ""
    if s.count(":") == 1:
        s = "0000:" + s
    return s


def find_diagnostics(explicit=""):
    if explicit:
        p = Path(explicit).expanduser().resolve()
        if not p.is_file():
            raise FileNotFoundError("diagnostics not found: %s" % p)
        return p
    env = os.environ.get("DIAGNOSTICS_BIN", "").strip()
    if env:
        p = Path(env).expanduser().resolve()
        if p.is_file():
            return p
    found = []
    for root in (Path("/home"), Path("/opt"), Path("/root")):
        if not root.is_dir():
            continue
        for p in root.glob("diagnostics*/diagnostics"):
            if p.is_file() and os.access(p, os.X_OK):
                found.append(str(p.parent.resolve()))
    if found:
        try:
            from comm.tool_resolve import _score_diag_pkg
        except Exception:
            found.sort()
            return (Path(found[-1]) / "diagnostics").resolve()
        found.sort(key=_score_diag_pkg, reverse=True)
        if _score_diag_pkg(found[0]) >= 0:
            return (Path(found[0]) / "diagnostics").resolve()
    raise FileNotFoundError("diagnostics not found; pass --diagnostics /path/to/diagnostics")


def _parse_switch_list_text(out):
    rows = []
    for raw in (out or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("Index/") or ("FwVersion" in line and "SwitchID" in line):
            continue
        if line.startswith("[ERROR]") or line.startswith("[WARN]"):
            continue
        parts = line.split()
        if len(parts) < 8 or not parts[0].endswith(")"):
            continue
        idx = parts[0].rstrip(")")
        if not idx.isdigit():
            continue
        rows.append({
            "index": idx,
            "name": parts[1],
            "switch_id": parts[2],
            "sn": parts[3],
            "fw": parts[4],
            "nvme": parts[5],
            "mep_bdf": parts[6].lower(),
            "type": parts[7],
        })
    return rows


def _switch_list_guard():
    """Repo ``comm`` package, or the flat copy uploaded beside this script."""
    import importlib

    here = os.path.dirname(os.path.abspath(__file__))
    last_error = None
    for name in ("comm.switch_list_guard", "switch_list_guard"):
        try:
            return importlib.import_module(name)
        except ImportError as exc:
            last_error = exc
    for folder in (here, os.path.join(os.path.dirname(here), "comm"), os.path.dirname(here), "/home"):
        if folder and os.path.isdir(folder) and folder not in sys.path:
            sys.path.insert(0, folder)
        for name in ("comm.switch_list_guard", "switch_list_guard"):
            try:
                return importlib.import_module(name)
            except ImportError as exc:
                last_error = exc
    raise last_error or ImportError("switch_list_guard")


def list_switches(diag):
    """Parse diagnostics --list. Retry while live switch MEPs are missing."""
    guard = _switch_list_guard()

    def _run_list():
        return _run([str(diag), "--list"], cwd=diag.parent)

    return guard.collect_complete_switch_list(_run_list, _parse_switch_list_text)


def discover_switch_indices(diag, listed=None, probe_max=8):
    """Union of --list indices and indices whose `port all` returns rows.

    --list can intermittently omit a switch while `-i N port all` still works.
    """
    indices = []
    seen = set()
    for s in listed or []:
        try:
            i = int(s.get("index"))
        except (TypeError, ValueError):
            continue
        if i not in seen:
            seen.add(i)
            indices.append(i)
    for i in range(int(probe_max)):
        if i in seen:
            continue
        try:
            txt = _run([str(diag), "-i", str(i), "port", "all"], cwd=diag.parent, timeout=90.0)
            if parse_port_all(txt):
                seen.add(i)
                indices.append(i)
        except Exception:
            continue
    return indices or [0]


def parse_port_all(text):
    """Parse ``diagnostics -i N port all`` rows.

    Skip dashed underlines; only stop at the trailing Host Ports / Ports section.
    """
    ports = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("Stn") or s.startswith("Type:"):
            continue
        if s.startswith("Host Ports") or s == "Ports" or s.startswith("Ports "):
            break
        if set(s) <= {"-", "=", " "} or s.startswith("---"):
            continue
        parts = s.split()
        if len(parts) < 8 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        # Stn Port Type ... PBus State  (LinkSpeed/LinkWidth may contain "-" tokens)
        ports.append({
            "stn": parts[0],
            "port": parts[1],
            "type": parts[2],
            "pbus": parts[-2].lower(),
            "state": parts[-1],
        })
    return ports


def parse_port_detail(text):
    info = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        key, val = key.strip(), val.strip()
        if key == "Port Number":
            info["port"] = val
        elif key == "Station Number":
            info["stn"] = val
        elif key == "Port Type":
            info["type"] = val
        elif key == "Link Status":
            info["state"] = val
        elif key == "Link Speed":
            info["speed"] = val
        elif key == "Link Width":
            info["width"] = val
        elif key == "Primary Bus Number":
            info["primary_bus"] = val.lower().replace("0x", "")
        elif key == "Bus Configuration":
            m = re.search(
                r"Secondary Bus\s+(0x)?([0-9a-fA-F]+)\s+to\s+Subordinate Bus\s+(0x)?([0-9a-fA-F]+)",
                val,
                re.I,
            )
            if m:
                info["secondary_bus"] = m.group(2).lower()
                info["subordinate_bus"] = m.group(4).lower()
        elif key == "Phys Slot Number":
            info["phys_slot"] = val.split()[0]
        elif key == "USP Port Number":
            info["usp_port"] = val.split()[0]
    return info


def list_pci_bridges(workers=8):
    out = _run(["bash", "-lc", "lspci -D -nn | awk '/PCI bridge|Bridge:/{print $1}'"], serialize=False)
    bdfs = [normalize_bdf(line.strip()) for line in out.splitlines() if line.strip()]
    bdfs = [b for b in bdfs if b]
    if not bdfs:
        return []

    def _one(bdf):
        try:
            prim = _run(["setpci", "-s", bdf, "PRIMARY_BUS.b"], serialize=False).strip()
            sec = _run(["setpci", "-s", bdf, "SECONDARY_BUS.b"], serialize=False).strip()
            sub = _run(["setpci", "-s", bdf, "SUBORDINATE_BUS.b"], serialize=False).strip()
        except Exception:
            try:
                prim = _run(["setpci", "-s", bdf, "18.b"], serialize=False).strip()
                sec = _run(["setpci", "-s", bdf, "19.b"], serialize=False).strip()
                sub = _run(["setpci", "-s", bdf, "1a.b"], serialize=False).strip()
            except Exception:
                return None
        return {
            "bdf": bdf,
            "primary_bus": _norm_bus_hex(prim),
            "secondary_bus": _norm_bus_hex(sec),
            "subordinate_bus": _norm_bus_hex(sub),
        }

    bridges = []
    workers = max(1, min(int(workers), len(bdfs)))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for fut in as_completed([ex.submit(_one, b) for b in bdfs]):
            row = fut.result()
            if row:
                bridges.append(row)
    bridges.sort(key=lambda x: x["bdf"])
    return bridges


class PciSnapshot:
    def __init__(self):
        self._by_bdf = {}
        self._by_bus = {}
        self._load()

    def _load(self):
        try:
            out = _run(["lspci", "-D"], serialize=False)
        except Exception:
            out = ""
        for line in out.splitlines():
            m = re.match(
                r"^(0000:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F])\s+(.*)$",
                line,
            )
            if not m:
                continue
            bdf = m.group(1).lower()
            desc = m.group(2).strip()
            self._by_bdf[bdf] = desc
            bus = bdf.split(":")[1]
            self._by_bus.setdefault(bus, []).append(bdf)
        for bus in self._by_bus:
            self._by_bus[bus] = sorted(self._by_bus[bus])

    def devices_on_bus(self, bus_hex):
        bus = _norm_bus_hex(bus_hex)
        if not bus:
            return []
        return list(self._by_bus.get(bus) or [])

    def describe(self, bdf):
        return self._by_bdf.get(normalize_bdf(bdf), "")


def match_bridge(bridges, primary, secondary):
    prim = _norm_bus_hex(primary)
    sec = _norm_bus_hex(secondary)
    if not prim or not sec:
        return None
    hits = [b for b in bridges if b["primary_bus"] == prim and b["secondary_bus"] == sec]
    if not hits:
        return None
    for b in hits:
        if b["bdf"].split(":")[1] == prim:
            return b
    return hits[0]


def ltssm_cmd(diag, switch_index, port, count=1):
    c = 1 if count is None else int(count)
    return "cd %s && ./diagnostics -i %s ltssm -p %s -c %s" % (
        diag.parent, switch_index, port, c,
    )


def fwlog_cmd(diag, switch_index, which="cur"):
    """In-band switch firmware log. which: cur | last."""
    w = str(which or "cur").strip().lower() or "cur"
    if w not in ("cur", "last"):
        w = "cur"
    parent = diag.parent if hasattr(diag, "parent") else Path(str(diag)).parent
    return "cd %s && ./diagnostics -i %s fwlog %s" % (parent, switch_index, w)


def find_ports_for_bdfs(payload, bdfs):
    """Return unique (switch_index, port, matched_bdf) for bridge or downstream hits."""
    want = {normalize_bdf(b) for b in (bdfs or []) if normalize_bdf(b)}
    if not want:
        return []
    out = []
    seen = set()
    for m in (payload or {}).get("maps") or []:
        try:
            idx = int(m.get("switch_index"))
        except (TypeError, ValueError):
            continue
        for p in m.get("ports") or []:
            try:
                port = int(p.get("port"))
            except (TypeError, ValueError):
                continue
            hits = []
            pbdf = normalize_bdf(p.get("bdf") or "")
            if pbdf in want:
                hits.append(pbdf)
            for d in p.get("downstream") or []:
                dbdf = normalize_bdf(d.get("bdf") or "")
                if dbdf in want:
                    hits.append(dbdf)
            for hb in hits:
                key = (idx, port, hb)
                if key in seen:
                    continue
                seen.add(key)
                out.append({"switch_index": idx, "port": port, "bdf": hb})
    return out


def map_switch(diag, index, bridges=None, workers=1, pci=None):
    """Map one switch. workers is kept for API compat but diagnostics stays serial."""
    if bridges is None:
        bridges = list_pci_bridges()
    if pci is None:
        pci = PciSnapshot()
    port_all = _run([str(diag), "-i", str(index), "port", "all"], cwd=diag.parent, timeout=120.0)
    low = (port_all or "").lower()
    if "unsupportted project" in low or "unsupported project" in low:
        raise RuntimeError(
            "diagnostics port all unsupported for this switch (index=%s): %s"
            % (index, (port_all or "").strip().splitlines()[0][:200])
        )
    port_rows = parse_port_all(port_all)
    if not port_rows and "[error]" in low:
        raise RuntimeError(
            "diagnostics port all failed (index=%s, empty ports): %s"
            % (index, (port_all or "").strip().splitlines()[0][:200])
        )

    mapped_list = []
    for row in port_rows:
        port_n = int(row["port"])
        detail_txt = _run(
            [str(diag), "-i", str(index), "port", str(port_n)],
            cwd=diag.parent,
            timeout=120.0,
        )
        detail = parse_port_detail(detail_txt)
        # Prefer per-port detail; fall back to port-all PBus for primary only.
        prim = detail.get("primary_bus") or row.get("pbus", "")
        sec = detail.get("secondary_bus") or ""
        br = match_bridge(bridges, prim, sec)
        children = []
        if sec:
            for cbdf in pci.devices_on_bus(sec):
                if br and normalize_bdf(cbdf) == normalize_bdf(br["bdf"]):
                    continue
                children.append({"bdf": cbdf, "desc": pci.describe(cbdf)})
        mapped_list.append({
            "switch_index": index,
            "port": port_n,
            "stn": detail.get("stn") or row.get("stn"),
            "type": detail.get("type") or row.get("type"),
            "state": detail.get("state") or row.get("state"),
            "speed": detail.get("speed", ""),
            "width": detail.get("width", ""),
            "primary_bus": _norm_bus_hex(prim),
            "secondary_bus": _norm_bus_hex(sec),
            "subordinate_bus": _norm_bus_hex(detail.get("subordinate_bus", "")),
            "phys_slot": detail.get("phys_slot", ""),
            "usp_port": detail.get("usp_port", ""),
            "bdf": br["bdf"] if br else "",
            "bdf_desc": pci.describe(br["bdf"]) if br else "",
            "downstream": children,
            "match_ok": bool(br),
            "ltssm_cmd": ltssm_cmd(diag, index, port_n),
        })

    # Sanity: many ports sharing one BDF => detail parse / tool race failed.
    bdf_hits = {}
    for p in mapped_list:
        b = p.get("bdf") or ""
        if not b:
            continue
        bdf_hits.setdefault(b, []).append(p.get("port"))
    dupes = {b: ports for b, ports in bdf_hits.items() if len(ports) > 1}
    if dupes:
        print(
            "WARNING: switch %s multiple ports mapped to same BDF (likely bad Prim/Sec): %s"
            % (index, dupes),
            file=sys.stderr,
        )

    return {
        "switch_index": index,
        "diagnostics": str(diag),
        "ports": mapped_list,
        "duplicate_bdf": dupes,
    }


def build_port_bdf_map(diagnostics="", indices=None, workers=1, probe_max=8):
    diag = find_diagnostics(diagnostics)
    guard = _switch_list_guard()

    def _build_once():
        switches = list_switches(diag)
        if indices is None:
            use_indices = discover_switch_indices(diag, listed=switches, probe_max=probe_max)
        else:
            use_indices = [int(i) for i in indices]
        # setpci bridge scan can stay parallel; diagnostics mapping is serial.
        bridges = list_pci_bridges(workers=max(1, int(workers or 1)))
        pci = PciSnapshot()
        maps = []
        errors = []
        for idx in use_indices:
            try:
                maps.append(map_switch(diag, int(idx), bridges=bridges, workers=1, pci=pci))
            except Exception as e:
                errors.append({"switch_index": int(idx), "error": str(e)})
                print("ERROR mapping switch %s: %s" % (idx, e), file=sys.stderr)
        if not maps and errors:
            raise RuntimeError("port↔bdf map failed for all switches: %s" % errors)
        return switches, use_indices, maps, errors

    switches, indices, maps, errors = _build_once()
    reason = guard.maps_mismatch_reason(switches, maps)
    if reason:
        print("Port map does not match --list, rebuild once: %s" % reason, file=sys.stderr)
        switches, indices, maps, errors = _build_once()
        reason = guard.maps_mismatch_reason(switches, maps)
        if reason:
            raise RuntimeError("port map does not match diagnostics --list: %s" % reason)
    return {
        "diagnostics": str(diag),
        "switches": switches,
        "indices": indices,
        "maps": maps,
        "errors": errors,
    }


def print_table(result):
    print("=" * 110)
    print("Switch index=%s  diagnostics=%s" % (result.get("switch_index"), result.get("diagnostics")))
    print("=" * 110)
    hdr = (
        f"{'Port':>4} {'Type':<4} {'State':<5} {'Prim':>4} {'Sec':>4} "
        f"{'BDF':<14} Downstream"
    )
    print(hdr)
    print("-" * len(hdr))
    for p in result.get("ports") or []:
        ds = ",".join(d["bdf"] for d in (p.get("downstream") or [])[:3])
        if len(p.get("downstream") or []) > 3:
            ds += ",..."
        print(
            f"{p['port']:>4} {str(p.get('type') or ''):<4} {str(p.get('state') or ''):<5} "
            f"{p.get('primary_bus') or '-':>4} {p.get('secondary_bus') or '-':>4} "
            f"{(p.get('bdf') or 'UNMATCHED'):<14} {ds}"
        )
    unmatched = [p["port"] for p in result.get("ports") or [] if not p.get("match_ok")]
    if unmatched:
        print("WARNING: unmatched ports: %s" % unmatched)
    if result.get("duplicate_bdf"):
        print("WARNING: duplicate BDF mapping: %s" % result.get("duplicate_bdf"))


def main():
    ap = argparse.ArgumentParser(description="Map Switch Port <-> Host PCI BDF (stress-compatible)")
    ap.add_argument("--diagnostics", default="", help="path to diagnostics binary")
    ap.add_argument(
        "-i", "--index", action="append", type=int, default=None,
        help="switch index (repeatable); default: --list + probe",
    )
    ap.add_argument(
        "--indices", default="",
        help="comma-separated switch indices, e.g. 0,1 (overrides repeated -i)",
    )
    ap.add_argument("-o", "--output", default="", help="write JSON result")
    ap.add_argument(
        "-j", "--jobs", type=int, default=1,
        help="reserved; diagnostics port queries always run sequentially",
    )
    ap.add_argument("--probe-max", type=int, default=8, help="probe switch indices in [0, probe_max)")
    ap.add_argument("--json", action="store_true", help="print JSON to stdout")
    ap.add_argument("--quiet", action="store_true", help="suppress table output")
    args = ap.parse_args()

    indices = None
    if args.indices.strip():
        indices = [int(x) for x in args.indices.split(",") if str(x).strip() != ""]
    elif args.index:
        indices = list(args.index)

    try:
        payload = build_port_bdf_map(
            diagnostics=args.diagnostics,
            indices=indices,
            workers=1,
            probe_max=max(1, int(args.probe_max or 8)),
        )
    except Exception as e:
        print("ERROR: %s" % e, file=sys.stderr)
        return 1

    if args.output:
        Path(args.output).write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        print("wrote %s" % args.output)

    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    elif not args.quiet:
        print("switches=%s indices=%s" % (
            [(s.get("index"), s.get("mep_bdf")) for s in (payload.get("switches") or [])],
            payload.get("indices"),
        ))
        for r in payload.get("maps") or []:
            print_table(r)
            print()
    # Non-zero if any switch failed or duplicate BDF detected
    if payload.get("errors"):
        return 2
    if any((m.get("duplicate_bdf") or {}) for m in (payload.get("maps") or [])):
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
