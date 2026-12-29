#!/usr/bin/env python3
"""Machine-readable run results for test platforms & humans.

See docs/PLATFORM_CONTRACT.md. Every entry / workflow step should leave a
``result.json`` (and workflow leaves ``workflow_result.json``) under the
current run directory — never under historical log trees.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Union

SCHEMA_VERSION = "1.0"

# Platform may set these; workflow also sets from step.case_id / case_ids
TEST_CASE_ID_ENV = "TEST_CASE_ID"
TEST_CASE_IDS_ENV = "TEST_CASE_IDS"  # comma-separated
WORKFLOW_STEP_ID_ENV = "WORKFLOW_STEP_ID"

RESULT_NAME = "result.json"
WORKFLOW_RESULT_NAME = "workflow_result.json"

Status = str  # PASS | FAIL | ERROR | SKIP


def run_stamp() -> str:
    """Unified timestamp for directory / file names: YYYYMMDDHHMMSS (no underscore)."""
    try:
        from comm.logger import run_stamp as _rs
        return _rs()
    except Exception:
        return datetime.now().strftime("%Y%m%d%H%M%S")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_status(passed: Optional[bool] = None, exit_code: Optional[int] = None,
                     status: Optional[str] = None) -> Status:
    if status:
        s = str(status).strip().upper()
        if s in ("PASS", "PASSED", "OK", "SUCCESS"):
            return "PASS"
        if s in ("FAIL", "FAILED", "FAILURE"):
            return "FAIL"
        if s in ("SKIP", "SKIPPED"):
            return "SKIP"
        if s in ("ERROR", "ERR"):
            return "ERROR"
    if passed is True:
        return "PASS"
    if passed is False:
        return "FAIL"
    if exit_code is None:
        return "ERROR"
    return "PASS" if int(exit_code) == 0 else "FAIL"


def _split_ids(text: str) -> List[str]:
    out: List[str] = []
    for part in str(text or "").replace(";", ",").split(","):
        p = part.strip()
        if p and p not in out:
            out.append(p)
    return out


def parse_case_ids(*values) -> List[str]:
    """Accept case_id / case_ids as str (comma-separated), list, or mixed."""
    out: List[str] = []
    for val in values:
        if val is None:
            continue
        if isinstance(val, (list, tuple)):
            for x in val:
                for p in _split_ids(str(x)):
                    if p not in out:
                        out.append(p)
        else:
            for p in _split_ids(str(val)):
                if p not in out:
                    out.append(p)
    return out


def _looks_like_item_id(text: str) -> bool:
    """Script-stable item_id prefixes (gpu.* / net.* / ib.* / shared.*)."""
    s = str(text or "").strip().lower()
    return s.startswith(("gpu.", "net.", "ib.", "shared."))


def normalize_case_map(raw: Optional[Dict[str, str]]) -> Dict[str, str]:
    """Normalize to canonical **case_id → item_id**.

    Preferred YAML::

        case_map:
          TC-GPU-SW4-D2H: gpu.sw4.d2h

    Legacy (item_id → case_id) is auto-inverted when most keys look like item_ids.
    """
    if not raw:
        return {}
    pairs = [
        (str(k).strip(), str(v).strip())
        for k, v in raw.items()
        if k is not None and v is not None and str(k).strip() and str(v).strip()
    ]
    if not pairs:
        return {}
    item_like_keys = sum(1 for k, _ in pairs if _looks_like_item_id(k))
    if item_like_keys > len(pairs) / 2:
        # Legacy orientation: item_id → case_id
        return {case_id: item_id for item_id, case_id in pairs}
    return {case_id: item_id for case_id, item_id in pairs}


def parse_case_map(raw) -> Dict[str, str]:
    """Parse case_map; always returns case_id → item_id."""
    if not raw:
        return {}
    if isinstance(raw, dict):
        return normalize_case_map(
            {str(k).strip(): str(v).strip() for k, v in raw.items() if k and v}
        )
    if isinstance(raw, str) and raw.strip().startswith("{"):
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                return parse_case_map(data)
        except ValueError:
            return {}
    return {}


def case_ids_from_env() -> List[str]:
    return parse_case_ids(
        os.environ.get(TEST_CASE_ID_ENV),
        os.environ.get(TEST_CASE_IDS_ENV),
    )


def case_map_from_env() -> Dict[str, str]:
    return parse_case_map(os.environ.get("CASE_MAP_JSON"))


def _slug(text: str, fallback: str = "item") -> str:
    import re
    s = re.sub(r"[^a-zA-Z0-9._-]+", "_", str(text or "").strip())
    s = s.strip("._-").lower()
    return (s[:80] if s else fallback)


def cases_from_gpu_summary(summary_path: Optional[str]) -> List[dict]:
    """Build fine-grained cases[] from gpu_perf summary.json.

    Prefer per-metric rows already in ``scenarios.<name>.items[]``::

        gpu.sw4.d2h / gpu.sw4.p2p_uni / gpu.sw4.all_reduce_perf …

    Also keep scenario-level rollup ``gpu.scenario.<name>`` and leftover
    ``gpu.check.<slug>`` for cross-scenario checks.
    """
    if not summary_path or not os.path.isfile(summary_path):
        return []
    try:
        with open(summary_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    items: List[dict] = []
    fail_texts = [
        str(ch.get("text") or "")
        for ch in (data.get("checks") or [])
        if isinstance(ch, dict) and not ch.get("ok")
    ]
    scenarios = data.get("scenarios") or {}
    if isinstance(scenarios, dict):
        for key, entry in scenarios.items():
            if not isinstance(entry, dict):
                entry = {}
            scen = _slug(key, key)
            title = str(entry.get("title") or key)
            blocked = str(entry.get("blocked") or "").strip()
            scen_fail = False
            for it in entry.get("items") or []:
                if not isinstance(it, dict):
                    continue
                metric = str(it.get("metric") or "").strip() or "metric"
                group = str(it.get("group") or "")
                label = str(it.get("label") or "")
                gbps = it.get("gbps")
                errors = it.get("errors") or []
                name = " ".join(x for x in (title, group, label or metric) if x).strip()
                # 判定：blocked→SKIP；有 errors / 关键 check 点名该 metric→FAIL；无数值→FAIL
                status = "PASS"
                msg = ""
                if blocked:
                    status = "SKIP"
                    msg = blocked
                elif errors:
                    status = "FAIL"
                    msg = "; ".join(str(e) for e in errors)
                    scen_fail = True
                else:
                    hit = [
                        t for t in fail_texts
                        if key in t and (metric in t or (label and label in t))
                    ]
                    if hit:
                        status = "FAIL"
                        msg = hit[0]
                        scen_fail = True
                    elif gbps is None:
                        status = "FAIL"
                        msg = "no gbps value"
                        scen_fail = True
                metrics = {}
                if gbps is not None:
                    metrics["gbps"] = gbps
                samples = it.get("samples_gbps") or []
                if samples:
                    metrics["samples_gbps"] = samples
                items.append({
                    "item_id": "gpu.%s.%s" % (scen, _slug(metric, metric)),
                    "name": name,
                    "status": status,
                    "metrics": metrics,
                    "message": msg,
                })
            # 场景级汇总（可选绑一个「整场景」用例）
            for sub in ("p2p", "d2d"):
                block = entry.get(sub) or {}
                if isinstance(block, dict) and block.get("ok") is False:
                    scen_fail = True
            items.append({
                "item_id": "gpu.scenario.%s" % scen,
                "name": title,
                "status": ("SKIP" if blocked else ("FAIL" if scen_fail else "PASS")),
                "metrics": {},
                "message": blocked or "",
            })
    # 未被 metric 覆盖的 checks（跨场景比较等）
    for i, ch in enumerate(data.get("checks") or []):
        if not isinstance(ch, dict):
            continue
        text = str(ch.get("text") or "")
        # 已能对应到某 metric 的 check 不再重复一条，避免爆炸
        if any(
            (m in text)
            for m in ("d2h", "h2d", "p2p_uni", "p2p_bi", "d2d_write", "d2d_read",
                      "all_reduce", "all_gather", "alltoall", "reduce_scatter")
        ) and any(s in text for s in ("sw4", "nofabric", "fabric")):
            continue
        items.append({
            "item_id": "gpu.check.%s" % _slug(text, "check_%s" % i),
            "name": text or ("check_%s" % i),
            "status": "PASS" if ch.get("ok") else "FAIL",
            "message": text,
            "ok": bool(ch.get("ok")),
        })
    return items


def cases_from_net_summary(summary_path: Optional[str]) -> List[dict]:
    """Build cases[] from net_perf/ib summary.json cases list."""
    if not summary_path or not os.path.isfile(summary_path):
        return []
    try:
        with open(summary_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    mode = str(data.get("mode") or "net").strip().lower() or "net"
    prefix = "ib" if mode == "ib" else "net"
    items: List[dict] = []
    for i, c in enumerate(data.get("cases") or []):
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or c.get("link") or "case_%s" % i)
        kind = str(c.get("kind") or "case")
        direction = str(c.get("mode") or "")
        item_id = "%s.%s.%s" % (
            prefix, _slug(kind, "case"),
            _slug("%s_%s" % (name, direction) if direction else name, "item_%s" % i),
        )
        metrics = {}
        for k in (
            "gbps", "min_gbps", "avg_gbps", "max_gbps", "forward_gbps", "reverse_gbps",
            "loss_pct", "threshold", "p50_us", "usec",
        ):
            if k in c and c[k] not in ("", None):
                metrics[k] = c[k]
        items.append({
            "item_id": item_id,
            "name": name,
            "status": c.get("verdict") or c.get("status") or "FAIL",
            "metrics": metrics,
            "message": str(c.get("link") or c.get("dev") or ""),
            "extra": {"kind": kind, "mode": direction},
        })
    return items


def write_json(path: str, data: dict) -> str:
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)
    return path


def apply_case_map(
    items: Sequence[dict],
    case_map: Optional[Dict[str, str]] = None,
) -> List[dict]:
    """Build ``cases[]`` driven by platform ``case_map`` (case_id → item_id).

    Flow:
      1. Author ``case_map`` first (see ``comm/config/case_item_catalog.yaml``).
      2. Script produces run items keyed by stable ``item_id``.
      3. For each case_id in the map, look up that item_id and write status.

    When ``case_map`` is set, mapped rows come first (platform write-back order).
    Unmapped run items are appended without ``case_id`` for diagnostics.
    Missing mapped item_ids become ``ERROR`` (map declared, run did not produce).
    """
    cmap = normalize_case_map(dict(case_map or {}))
    for k, v in case_map_from_env().items():
        cmap.setdefault(k, v)

    by_item: Dict[str, dict] = {}
    ordered_items: List[dict] = []
    for raw in items or []:
        if not isinstance(raw, dict):
            continue
        row = dict(raw)
        row["status"] = normalize_status(
            status=row.get("status"),
            passed=row.get("ok") if "ok" in row else None,
        )
        iid = str(row.get("item_id") or "").strip()
        if iid and iid not in by_item:
            by_item[iid] = row
        ordered_items.append(row)

    if not cmap:
        return ordered_items

    out: List[dict] = []
    used = set()  # type: set
    for case_id, item_id in cmap.items():
        src = by_item.get(item_id)
        if src is not None:
            row = dict(src)
            row["case_id"] = case_id
            row["item_id"] = item_id
            used.add(item_id)
        else:
            row = {
                "case_id": case_id,
                "item_id": item_id,
                "name": item_id,
                "status": "ERROR",
                "message": "item_id not produced by this run",
                "metrics": {},
            }
        out.append(row)

    for row in ordered_items:
        iid = str(row.get("item_id") or "").strip()
        if iid and iid in used:
            continue
        extra = dict(row)
        extra.setdefault("case_id", None)
        out.append(extra)
    return out


def build_entry_result(
    *,
    entry: str,
    status: Status,
    exit_code: int = 0,
    case_ids: Optional[Sequence[str]] = None,
    step_id: Optional[str] = None,
    host: Optional[str] = None,
    message: Optional[str] = None,
    metrics: Optional[dict] = None,
    artifacts: Optional[Sequence[str]] = None,
    cases: Optional[Sequence[dict]] = None,
    case_map: Optional[Dict[str, str]] = None,
    started_at: Optional[str] = None,
    ended_at: Optional[str] = None,
    extra: Optional[dict] = None,
) -> Dict[str, Any]:
    ids = parse_case_ids(*(case_ids if case_ids is not None else case_ids_from_env()))
    step = (step_id or os.environ.get(WORKFLOW_STEP_ID_ENV) or "").strip() or None
    cmap = normalize_case_map(case_map) if case_map is not None else case_map_from_env()
    overall = normalize_status(status=status, exit_code=exit_code)
    case_rows = apply_case_map(list(cases or []), case_map=cmap)
    # Map keys are the platform cases this step owns — prepend if not already listed.
    for cid in cmap:
        if cid not in ids:
            ids.append(cid)
    # 无细项时：多个 case_id 共用同一次结果（如 reboot 压测覆盖功能）
    if not case_rows and ids:
        case_rows = [
            {
                "item_id": "shared.run",
                "case_id": cid,
                "name": cid,
                "status": overall,
                "message": "same run result shared across case_ids",
            }
            for cid in ids
        ]
    for row in case_rows:
        cid = (row.get("case_id") or "").strip()
        if cid and cid not in ids:
            ids.append(cid)
    body: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "kind": "entry_result",
        "entry": entry,
        "step_id": step,
        "case_id": ids[0] if len(ids) == 1 else None,
        "case_ids": ids,
        "status": overall,
        "exit_code": int(exit_code),
        "host": host,
        "message": message or "",
        "started_at": started_at,
        "ended_at": ended_at or utc_now_iso(),
        "metrics": metrics or {},
        "artifacts": list(artifacts or []),
        "cases": case_rows,
    }
    if extra:
        body["extra"] = extra
    return body


def write_entry_result(log_dir: Optional[str], result: dict) -> Optional[str]:
    if not log_dir:
        return None
    path = os.path.join(log_dir, RESULT_NAME)
    # Prefer relative artifact paths under log_dir
    arts = []
    for a in result.get("artifacts") or []:
        ap = str(a)
        try:
            if os.path.isabs(ap) and ap.startswith(os.path.abspath(log_dir) + os.sep):
                arts.append(os.path.relpath(ap, log_dir))
            else:
                arts.append(ap)
        except Exception:
            arts.append(ap)
    result = dict(result)
    result["artifacts"] = arts
    result["log_dir"] = os.path.abspath(log_dir)
    return write_json(path, result)


def write_workflow_result(
    workflow_dir: Optional[str],
    *,
    name: str,
    steps: Sequence[Dict[str, Any]],
    stop_on_fail: bool = False,
    started_at: Optional[str] = None,
) -> Optional[str]:
    if not workflow_dir:
        return None
    statuses = [str(s.get("status") or "").upper() for s in steps]
    if any(status == "ERROR" for status in statuses):
        status = "ERROR"
    elif any(status not in ("PASS", "SKIP") for status in statuses):
        status = "FAIL"
    else:
        status = "PASS"
    body = {
        "schema_version": SCHEMA_VERSION,
        "kind": "workflow_result",
        "name": name,
        "status": status,
        "stop_on_fail": bool(stop_on_fail),
        "started_at": started_at,
        "ended_at": utc_now_iso(),
        "log_dir": os.path.abspath(workflow_dir),
        "steps": list(steps),
        "case_ids": sorted({
            cid
            for s in steps
            for cid in (s.get("case_ids") or ([s["case_id"]] if s.get("case_id") else []))
            if cid
        }),
    }
    return write_json(os.path.join(workflow_dir, WORKFLOW_RESULT_NAME), body)
