#!/usr/bin/env python3
"""GPU PCIe path snapshot and checks for gpu_perf.

Reads sysfs link state after the link is awake, plus nvidia-smi replay
counters when the driver exposes them. Verdicts stay rule-based:
post-load width must meet the path capability, Gen1 below the path speed
cap is idle and does not fail, Gen2 or higher below that cap fails, and
replay growth above the limit fails. H2D/D2H floors use the minimum speed
cap on the GPU path, times the trained width and the efficiency ratio.
Current Gen is not the speed basis, because idle GPUs fall back to Gen1
after traffic stops.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys

# PCIe payload GB/s per lane after encoding overhead.
_PAYLOAD_GBPS = {
    1: 0.250,
    2: 0.500,
    3: 0.985,
    4: 1.969,
    5: 3.938,
    6: 7.877,
}

_GT_TO_GEN = (
    (64.0, 6),
    (32.0, 5),
    (16.0, 4),
    (8.0, 3),
    (5.0, 2),
    (2.5, 1),
)


def norm_bdf(bus):
    text = str(bus or "").strip().lower()
    if text.startswith("00000000:"):
        text = "0000:" + text.split(":", 1)[1]
    elif text and not text.startswith("0000:") and text.count(":") == 1:
        text = "0000:" + text
    return text


def read_text(path):
    text_path = str(path or "")
    if text_path.startswith("/sys/"):
        try:
            proc = subprocess.run(
                [sys.executable, "-c",
                 "import sys\n"
                 "sys.stdout.write(open(sys.argv[1], encoding='utf-8', errors='replace').read())",
                 text_path],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=5,
                text=True,
            )
        except (OSError, subprocess.TimeoutExpired):
            return ""
        if proc.returncode != 0:
            return ""
        return proc.stdout or ""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def parse_link_speed(text):
    """Return (GT/s or None, Gen or None) from sysfs speed text."""
    matched = re.search(r"([0-9]+(?:\.[0-9]+)?)", str(text or ""))
    if not matched:
        return None, None
    gt = float(matched.group(1))
    for threshold, gen in _GT_TO_GEN:
        if gt + 1e-6 >= threshold:
            return gt, gen
    return gt, None


def parse_width(text):
    matched = re.search(r"([0-9]+)", str(text or ""))
    if not matched:
        return None
    return int(matched.group(1))


def payload_gbps(gen, width, mps=None):
    """Unidirectional payload GB/s. MPS, when known, applies TLP overhead."""
    try:
        gen_i = int(gen)
        width_i = int(width)
    except (TypeError, ValueError):
        return None
    per = _PAYLOAD_GBPS.get(gen_i)
    if not per or width_i <= 0:
        return None
    raw = per * width_i
    try:
        mps_i = int(mps)
    except (TypeError, ValueError):
        mps_i = 0
    if mps_i > 0:
        return raw * mps_i / float(mps_i + 20)
    return raw


def parse_replay_counter(text):
    matched = re.search(r"Replay Counter\s*:\s*([0-9]+)", str(text or ""), re.I)
    if not matched:
        return None
    return int(matched.group(1))


def _run(argv, timeout=15):
    try:
        proc = subprocess.run(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            text=True,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""
    return proc.returncode, proc.stdout or ""


def gpu_bdf(index):
    code, out = _run([
        "nvidia-smi",
        "--query-gpu=pci.bus_id",
        "--format=csv,noheader",
        "-i",
        str(index),
    ])
    if code != 0:
        return ""
    line = (out or "").strip().splitlines()
    return norm_bdf(line[0]) if line else ""


def read_replay(index):
    code, out = _run(["nvidia-smi", "-q", "-i", str(index)], timeout=20)
    if code != 0:
        return None
    return parse_replay_counter(out)


def read_mps_bytes(bdf):
    short = norm_bdf(bdf)
    if short.startswith("0000:"):
        short = short.split(":", 1)[1]
    code, out = _run(["lspci", "-s", short, "-vv"], timeout=20)
    if code != 0:
        return None
    for line in out.splitlines():
        if "MaxPayload" in line and "DevCap" not in line and "MaxReadReq" in line:
            matched = re.search(r"MaxPayload\s+([0-9]+)\s+bytes", line)
            if matched:
                return int(matched.group(1))
    return None


_GEN_TO_GTS = {
    1: "2.5",
    2: "5.0",
    3: "8.0",
    4: "16.0",
    5: "32.0",
    6: "64.0",
}


def read_nvidia_link(index):
    """NVIDIA current/max Gen and width. sysfs drops to Gen1 as soon as traffic stops."""
    code, out = _run([
        "nvidia-smi",
        "--query-gpu=pcie.link.gen.current,pcie.link.gen.max,pcie.link.width.current,pcie.link.width.max",
        "--format=csv,noheader,nounits",
        "-i",
        str(index),
    ])
    if code != 0:
        return None
    parts = [part.strip() for part in (out or "").strip().split(",")]
    if len(parts) < 4:
        return None
    try:
        cur_gen = int(parts[0])
        max_gen = int(parts[1])
        cur_width = int(parts[2])
        max_width = int(parts[3])
    except ValueError:
        return None
    if cur_gen <= 0 or max_gen <= 0 or cur_width <= 0 or max_width <= 0:
        return None
    return cur_gen, max_gen, cur_width, max_width


_PCI_DIR = re.compile(
    r"^[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F]$"
)


def path_link_caps(bdf, sysfs_root="/sys/bus/pci/devices"):
    """Minimum max Gen and max width from the GPU up to the root port.

    Idle current speed is ignored. Each hop's max_link_speed / max_link_width
    is the capability of that segment. Missing hops are skipped.
    """
    short = norm_bdf(bdf)
    if not short:
        return None, None
    start = os.path.join(sysfs_root, short)
    if not os.path.exists(start) and short.startswith("0000:"):
        alt = os.path.join(sysfs_root, short.split(":", 1)[1])
        if os.path.exists(alt):
            start = alt
    if not os.path.exists(start):
        return None, None
    cur = os.path.realpath(start)
    gens = []
    widths = []
    seen = set()
    while cur and cur not in seen:
        seen.add(cur)
        base = os.path.basename(cur)
        if _PCI_DIR.match(base):
            _gt, gen = parse_link_speed(read_text(os.path.join(cur, "max_link_speed")))
            width = parse_width(read_text(os.path.join(cur, "max_link_width")))
            if gen:
                gens.append(gen)
            if width and width > 0:
                widths.append(width)
        parent = os.path.dirname(cur)
        parent_base = os.path.basename(parent)
        if parent == cur or parent_base.startswith("pci") or not _PCI_DIR.match(parent_base):
            break
        cur = parent
    return (min(gens) if gens else None, min(widths) if widths else None)


def link_speed_basis(row):
    """Gen used for bandwidth theory: path min speed cap, then GPU cap.

    Current Gen is only a fallback when neither cap was read. Idle Gen1
    must not lower the floor.
    """
    row = row or {}
    for key in ("path_max_gen", "max_gen", "cur_gen"):
        try:
            gen = int(row.get(key))
        except (TypeError, ValueError):
            continue
        if gen > 0:
            break
    else:
        gen = None
    width = row.get("cur_width")
    if width is None:
        width = row.get("path_max_width") or row.get("max_width")
    try:
        width = int(width)
    except (TypeError, ValueError):
        width = None
    if width is not None and width <= 0:
        width = None
    return gen, width


def snapshot_one(index, sysfs_root="/sys/bus/pci/devices"):
    bdf = gpu_bdf(index)
    rec = {
        "index": int(index),
        "bdf": bdf,
        "cur_speed": "",
        "max_speed": "",
        "cur_gen": None,
        "max_gen": None,
        "cur_width": None,
        "max_width": None,
        "path_max_gen": None,
        "path_max_width": None,
        "replay": None,
        "mps": None,
    }
    if not bdf:
        return rec
    base = os.path.join(sysfs_root, bdf)
    rec["cur_speed"] = read_text(os.path.join(base, "current_link_speed")).strip()
    rec["max_speed"] = read_text(os.path.join(base, "max_link_speed")).strip()
    rec["cur_width"] = parse_width(read_text(os.path.join(base, "current_link_width")))
    rec["max_width"] = parse_width(read_text(os.path.join(base, "max_link_width")))
    _gt, rec["cur_gen"] = parse_link_speed(rec["cur_speed"])
    _gt, rec["max_gen"] = parse_link_speed(rec["max_speed"])
    # Live DUT only. Unit tests pass a fake sysfs root and must keep those values.
    if sysfs_root == "/sys/bus/pci/devices":
        smi = read_nvidia_link(index)
        if smi:
            cur_gen, max_gen, cur_width, max_width = smi
            rec["cur_gen"] = cur_gen
            rec["max_gen"] = max_gen
            rec["cur_width"] = cur_width
            rec["max_width"] = max_width
            rec["cur_speed"] = "%s GT/s PCIe" % _GEN_TO_GTS.get(cur_gen, cur_gen)
            rec["max_speed"] = "%s GT/s PCIe" % _GEN_TO_GTS.get(max_gen, max_gen)
    path_gen, path_width = path_link_caps(bdf, sysfs_root=sysfs_root)
    caps = [item for item in (path_gen, rec.get("max_gen")) if item]
    rec["path_max_gen"] = min(caps) if caps else None
    width_caps = [item for item in (path_width, rec.get("max_width")) if item]
    rec["path_max_width"] = min(width_caps) if width_caps else None
    rec["replay"] = read_replay(index)
    rec["mps"] = read_mps_bytes(bdf)
    return rec


def snapshot_gpus(gpus, sysfs_root="/sys/bus/pci/devices"):
    return [snapshot_one(gpu, sysfs_root=sysfs_root) for gpu in gpus]


def _by_index(rows):
    out = {}
    for row in rows or []:
        try:
            out[int(row.get("index"))] = row
        except (TypeError, ValueError):
            continue
    return out


def evaluate_link(pre_rows, post_rows, replay_max=10):
    """Return list of (ok, text) for link capability, stability, replay."""
    checks = []
    pre = _by_index(pre_rows)
    post = _by_index(post_rows)
    indexes = sorted(set(pre) | set(post))
    if not indexes:
        checks.append((False, "PCIe 链路快照为空"))
        return checks
    for idx in indexes:
        before = pre.get(idx) or {}
        after = post.get(idx) or {}
        bdf = after.get("bdf") or before.get("bdf") or ""
        label = "GPU %s %s" % (idx, bdf or "")
        cur_gen = after.get("cur_gen")
        max_gen = after.get("path_max_gen") or after.get("max_gen")
        cur_width = after.get("cur_width")
        max_width = after.get("path_max_width") or after.get("max_width")
        if cur_gen is None or max_gen is None or cur_width is None or max_width is None:
            checks.append((False, "%s 负载后读不到 Gen/Width 能力" % label.strip()))
        else:
            # Only Gen1 is treated as idle fallback. Gen2+ below the path cap stays a failure.
            idle_gen1 = cur_gen == 1 and cur_gen < max_gen
            ok = cur_width >= max_width and (cur_gen >= max_gen or idle_gen1)
            speed_note = "，当前 Gen1 低于链路最小 speed cap，按空闲降速" if idle_gen1 else ""
            checks.append((
                ok,
                "%s 负载后 Gen%s x%s，链路最小能力 Gen%s x%s%s"
                % (label.strip(), cur_gen, cur_width, max_gen, max_width, speed_note),
            ))
        pre_gen = before.get("cur_gen")
        pre_width = before.get("cur_width")
        if None not in (pre_gen, pre_width, cur_gen, cur_width):
            # A drop back to Gen1 after traffic stops is idle. Other speed or width drops fail.
            stable = cur_width >= pre_width and (cur_gen >= pre_gen or cur_gen == 1)
            checks.append((
                stable,
                "%s 负载前后 Gen%s x%s -> Gen%s x%s"
                % (label.strip(), pre_gen, pre_width, cur_gen, cur_width),
            ))
        pre_replay = before.get("replay")
        post_replay = after.get("replay")
        if pre_replay is None or post_replay is None:
            checks.append((True, "%s replay counter 不可用，跳过" % label.strip()))
        elif post_replay < pre_replay:
            checks.append((True, "%s replay counter 回绕，跳过差值" % label.strip()))
        else:
            delta = post_replay - pre_replay
            checks.append((
                delta <= int(replay_max),
                "%s replay 增量 %s（门限 %s）" % (label.strip(), delta, replay_max),
            ))
    return checks


def host_pairs(gpus, samples, matrix=None):
    """Zip GPU ids with H2D/D2H samples when the count matches.

    nvbandwidth memcpy matrices are usually one value per GPU. When the
    flattened sample list does not match, try one value per matrix row,
    then one row with one value per GPU.
    """
    gpus = [int(g) for g in (gpus or [])]
    samples = [float(v) for v in (samples or [])]
    if gpus and samples and len(samples) == len(gpus):
        return list(zip(gpus, samples))
    rows = matrix or []
    extracted = []
    if rows and gpus:
        if len(rows) == len(gpus):
            for row in rows:
                vals = [float(v) for v in (row or []) if v is not None]
                if len(vals) != 1:
                    extracted = []
                    break
                extracted.append(vals[0])
        if not extracted and len(rows) == 1:
            vals = [float(v) for v in (rows[0] or []) if v is not None]
            if len(vals) == len(gpus):
                extracted = vals
    if gpus and extracted and len(extracted) == len(gpus):
        return list(zip(gpus, extracted))
    return None


def resolve_theory_ratio(theory_pct=None, eff_min=None):
    """Return a 0..1 ratio. Values > 1 are treated as percent.

    Explicit --pcie-eff-min wins when set, so older command lines keep working.
    """
    raw = eff_min if eff_min is not None else theory_pct
    if raw is None:
        raw = 65.0
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 0.0
    if value > 1.0:
        value = value / 100.0
    if value < 0:
        return 0.0
    return value


def min_card_floor(post_rows, gpus, mps, eff_min, fallback):
    """Lowest per-card floor in this GPU set, for D2D/P2P pair samples."""
    by_idx = _by_index(post_rows)
    needs = []
    theos = []
    sources = []
    for gpu in gpus or []:
        need, theo, source = card_floor(by_idx.get(int(gpu)) or {}, mps, eff_min, fallback)
        needs.append(need)
        if theo is not None:
            theos.append(theo)
        sources.append(source)
    if not needs:
        try:
            return float(fallback), None, "fallback"
        except (TypeError, ValueError):
            return 40.0, None, "fallback"
    source = "theory" if sources and all(item == "theory" for item in sources) else "fallback"
    theo = min(theos) if theos and source == "theory" else None
    return min(needs), theo, source


def card_floor(row, mps, eff_min, fallback):
    """Per-card GB/s floor from negotiated link theory, else fallback."""
    try:
        ratio = float(eff_min)
    except (TypeError, ValueError):
        ratio = 0.0
    try:
        fallback_v = float(fallback)
    except (TypeError, ValueError):
        fallback_v = 40.0
    if ratio <= 0:
        return fallback_v, None, "fallback"
    card_mps = (row or {}).get("mps") or mps
    try:
        mps_ok = int(card_mps) > 0
    except (TypeError, ValueError):
        mps_ok = False
    theo = None
    if mps_ok:
        gen, width = link_speed_basis(row)
        theo = payload_gbps(gen, width, card_mps)
    if theo is None or theo <= 0:
        return fallback_v, theo, "fallback"
    return theo * ratio, theo, "theory"


def evaluate_efficiency(post_rows, samples, gpus, mps, eff_min, metric):
    """Each sample must reach eff_min of the negotiated-link payload."""
    checks = []
    if not samples or not gpus or len(samples) != len(gpus):
        checks.append((False, "%s 无法按卡对齐带宽和 PCIe 快照" % metric))
        return checks
    post = _by_index(post_rows)
    try:
        ratio = float(eff_min)
    except (TypeError, ValueError):
        ratio = 0.0
    if ratio <= 0:
        return checks
    for gpu, sample in zip(gpus, samples):
        row = post.get(int(gpu)) or {}
        card_mps = row.get("mps") if row.get("mps") else mps
        try:
            mps_ok = int(card_mps) > 0
        except (TypeError, ValueError):
            mps_ok = False
        if not mps_ok:
            checks.append((True, "GPU %s %s MPS 未知，效率门限跳过" % (gpu, metric)))
            continue
        gen, width = link_speed_basis(row)
        theo = payload_gbps(gen, width, card_mps)
        if theo is None or theo <= 0:
            checks.append((False, "GPU %s %s 无法按链路最小 speed cap 计算理论带宽" % (gpu, metric)))
            continue
        need = theo * ratio
        ok = float(sample) + 1e-9 >= need
        checks.append((
            ok,
            "GPU %s %s %.2f GB/s >= 链路最小 speed cap %.2f GB/s x %.0f%%"
            % (gpu, metric, float(sample), theo, ratio * 100.0),
        ))
    return checks
