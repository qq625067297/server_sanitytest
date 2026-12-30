#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import json
import logging
import os
import re
import shlex
import subprocess
import sys
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

try:
    import tomllib  # type: ignore
except Exception:
    tomllib = None


def now_ts() -> str:
    # Contract: YYYYMMDDHHMMSS (no underscore between date and time).
    try:
        from comm.logger import run_stamp
        return run_stamp()
    except Exception:
        return datetime.now().strftime("%Y%m%d%H%M%S")


def run(cmd: List[str], **kwargs) -> subprocess.CompletedProcess:
    capture_output = kwargs.pop("capture_output", None)
    if capture_output:
        kwargs.setdefault("stdout", subprocess.PIPE)
        kwargs.setdefault("stderr", subprocess.PIPE)
    text = kwargs.pop("text", None)
    if text:
        kwargs.setdefault("universal_newlines", True)
    # 未显式给超时时也要返回，避免探测命令死等。
    kwargs.setdefault("timeout", 30)
    return subprocess.run(cmd, **kwargs)


def setup_logger(name: str, log_file: Path, *, also_stdout: bool = True) -> logging.Logger:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if logger.handlers:
        return logger
    fmt = logging.Formatter(
        "[%(levelname)s] %(asctime)s [%(name)s] - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    if also_stdout:
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        logger.addHandler(sh)
    return logger


def child_logger(parent: logging.Logger, name: str, log_file: Path) -> logging.Logger:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(f"{parent.name}.{name}")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if not logger.handlers:
        fmt = logging.Formatter(
            "[%(levelname)s] %(asctime)s [%(name)s] - %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    return logger


def parse_duration(text: str) -> float:
    """Parse duration: '72h' / '30m' / '1800' / '1d' -> seconds."""
    s = str(text or "").strip().lower()
    if not s:
        raise ValueError("empty duration")
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([smhd]?)", s)
    if not m:
        raise ValueError(f"invalid duration: {text}")
    val = float(m.group(1))
    unit = m.group(2) or "s"
    mult = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}[unit]
    return val * mult


def load_config_file(path: Path) -> Dict:
    path = path.expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"config not found: {path}")
    text = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix.lower() in (".toml",):
        if tomllib is None:
            raise RuntimeError("tomllib unavailable; use JSON config")
        data = tomllib.loads(text)
    else:
        data = json.loads(text)
    if isinstance(data, dict) and isinstance(data.get("args"), dict):
        data = data["args"]
    if not isinstance(data, dict):
        raise ValueError("config root must be object")
    # extends / base
    base_key = None
    for k in ("extends", "base"):
        if k in data:
            base_key = k
            break
    if base_key:
        base_rel = Path(str(data.pop(base_key)))
        base_path = base_rel if base_rel.is_absolute() else (path.parent / base_rel)
        base = load_config_file(base_path)
        base.update(data)
        data = base
    return data


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def append_csv_row(path: Path, headers: List[str], row: Dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    new_file = not path.exists()
    with path.open("a", encoding="utf-8") as f:
        if new_file:
            f.write(",".join(headers) + "\n")
        vals = []
        for h in headers:
            v = row.get(h, "")
            s = str(v).replace(",", ";").replace("\n", " ").replace("\r", "")
            vals.append(s)
        f.write(",".join(vals) + "\n")


def nvidia_smi_gpus(logger: Optional[logging.Logger] = None) -> List[Dict[str, str]]:
    try:
        cp = run(
            ["nvidia-smi", "-L"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except FileNotFoundError:
        if logger:
            logger.warning("nvidia-smi 不可用")
        return []
    except Exception as e:
        if logger:
            logger.warning("nvidia-smi -L failed: %s", e)
        return []
    if cp.returncode != 0:
        if logger:
            logger.warning("nvidia-smi -L failed: rc=%s", cp.returncode)
        return []
    out = []
    for line in (cp.stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        # GPU 0: NVIDIA GeForce ... (UUID: GPU-xxx)
        m = re.match(r"GPU\s+(\d+):\s*(.+?)\s*\(UUID:\s*([^)]+)\)", line)
        if m:
            out.append({"index": m.group(1), "name": m.group(2).strip(), "uuid": m.group(3).strip(), "raw": line})
        else:
            out.append({"index": "", "name": line, "uuid": "", "raw": line})
    return out


def parse_gpu_temp_csv(text: str) -> List[Dict[str, str]]:
    """Parse `nvidia-smi --query-gpu=index,name,uuid,temperature.gpu` CSV."""
    rows: List[Dict[str, str]] = []
    for line in (text or "").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 4:
            continue
        if parts[0].lower() in ("index", "gpu"):
            continue
        temp = parts[3]
        if temp in ("[N/A]", "N/A", "[Not Supported]"):
            temp = ""
        rows.append(
            {
                "index": parts[0],
                "name": parts[1],
                "uuid": parts[2],
                "temp_c": temp,
            }
        )
    return rows


def nvidia_smi_temps(logger: Optional[logging.Logger] = None) -> List[Dict[str, str]]:
    """Return per-GPU temperature rows. Empty when nvidia-smi is missing or no GPU."""
    try:
        cp = run(
            [
                "nvidia-smi",
                "--query-gpu=index,name,uuid,temperature.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except FileNotFoundError:
        return []
    if cp.returncode != 0:
        if logger:
            logger.warning("nvidia-smi gpu temp failed: rc=%s", cp.returncode)
        return []
    return parse_gpu_temp_csv(cp.stdout or "")


def _load_diag_resolve():
    try:
        from lt_stress.diag_resolve import from_env_or_home
        return from_env_or_home
    except Exception:
        root = Path(__file__).resolve().parents[2]
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        try:
            from diag_resolve import from_env_or_home  # type: ignore
            return from_env_or_home
        except Exception:
            reboot = Path(__file__).resolve().parents[3]
            if str(reboot) not in sys.path:
                sys.path.insert(0, str(reboot))
            from lt_stress.diag_resolve import from_env_or_home
            return from_env_or_home


def ensure_diagnostics(zip_path: Path, extract_base: Path, logger: logging.Logger) -> Path:
    from_env_or_home = _load_diag_resolve()
    hit = from_env_or_home(log=logger.info)
    if hit:
        return hit

    zip_path = zip_path.expanduser().resolve() if zip_path else Path()
    if not zip_path.is_file():
        raise FileNotFoundError(
            "diagnostics zip not found: %s（也可设 DIAG_HOME=/home/<pkg>）" % zip_path
        )
    extract_base.mkdir(parents=True, exist_ok=True)

    root_dir: Optional[Path] = None
    with zipfile.ZipFile(zip_path, "r") as zf:
        tops = []
        for name in zf.namelist():
            if not name or name.endswith("/"):
                continue
            top = name.split("/", 1)[0]
            if top and top not in tops:
                tops.append(top)
        if len(tops) == 1:
            cand = extract_base / tops[0]
            if (cand / "diagnostics").is_file():
                root_dir = cand
        if root_dir is None:
            zf.extractall(extract_base)

    if root_dir is None:
        entries = [d for d in extract_base.iterdir() if d.is_dir()]
        for d in entries:
            if (d / "diagnostics").is_file():
                root_dir = d
                break
        if root_dir is None and len(entries) == 1:
            root_dir = entries[0]
    if root_dir is None:
        raise RuntimeError(f"cannot locate diagnostics extract dir under {extract_base}")

    diagnostics = root_dir / "diagnostics"
    if not diagnostics.is_file():
        found = sorted(root_dir.rglob("diagnostics"))
        if not found:
            raise RuntimeError(f"diagnostics binary missing under {root_dir}")
        diagnostics = found[0]
    try:
        mode = diagnostics.stat().st_mode
        os.chmod(diagnostics, mode | 0o111)
    except Exception as e:
        logger.warning("chmod diagnostics failed: %s", e)
    return diagnostics


def list_switches(
    diagnostics: Path,
    *,
    logger: Optional[logging.Logger] = None,
) -> List[Dict[str, str]]:
    """Parse `diagnostics --list` rows (Index/Name SwitchID SN FwVersion NvmeName PCIAddr Type)."""
    def _run_list():
        cp = run(
            [str(diagnostics), "--list"],
            capture_output=True,
            text=True,
            check=False,
            cwd=str(diagnostics.parent),
            timeout=120,
        )
        if cp.returncode != 0 and logger:
            logger.warning("diagnostics --list rc=%s", cp.returncode)
        return (cp.stdout or "") + "\n" + (cp.stderr or "")

    try:
        from comm.switch_list_guard import collect_complete_switch_list
    except ImportError:
        collect_complete_switch_list = None
    if collect_complete_switch_list is not None:
        return collect_complete_switch_list(
            _run_list,
            _parse_multi_switch_list,
            log=(lambda msg: logger.warning("%s", msg)) if logger else None,
        )
    return _parse_multi_switch_list(_run_list())


def _parse_multi_switch_list(text: str) -> List[Dict[str, str]]:
    switches: List[Dict[str, str]] = []
    pat = re.compile(
        r"^(\d+)\)\s+(\S+)\s+(\d+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(0000:[0-9a-fA-F:.]+)\s+(\S+)"
    )
    for line in (text or "").splitlines():
        m = pat.match(line.strip())
        if not m:
            continue
        switches.append(
            {
                "index": m.group(1),
                "name": m.group(2),
                "switch_id": m.group(3),
                "sn": m.group(4),
                "fw": m.group(5),
                "nvme": m.group(6),
                "pci": m.group(7).lower(),
                "mep_bdf": m.group(7).lower(),
                "type": m.group(8),
                "raw": line.strip(),
            }
        )
    return switches


def log_switch_info(
    logger: logging.Logger,
    *,
    diag_zip: str = "",
    extract_base: Optional[Path] = None,
    out_json: Optional[Path] = None,
) -> List[Dict[str, str]]:
    """测试前收集 diagnostics --list 并打印。"""
    try:
        zip_path = Path(diag_zip).expanduser() if diag_zip else Path()
        base = extract_base or Path("/tmp/multi_stress_diag")
        diagnostics = ensure_diagnostics(zip_path, base, logger)
        switches = list_switches(diagnostics, logger=None)
    except Exception as e:
        logger.warning("收集 Switch 信息失败: %s", e)
        return []

    logger.info("========== Switch Info (diagnostics --list) ==========")
    logger.info("diagnostics=%s", diagnostics)
    if not switches:
        logger.warning("未发现 Switch（--list 为空）")
    else:
        logger.info("共 %s 个 Switch:", len(switches))
        for sw in switches:
            logger.info(
                "  [%s] name=%s switch_id=%s sn=%s fw=%s nvme=%s pci=%s type=%s",
                sw.get("index", ""),
                sw.get("name", ""),
                sw.get("switch_id", ""),
                sw.get("sn", ""),
                sw.get("fw", ""),
                sw.get("nvme", ""),
                sw.get("pci", ""),
                sw.get("type", ""),
            )
    logger.info("======================================================")

    if out_json is not None:
        try:
            write_json(out_json, {"diagnostics": str(diagnostics), "switches": switches})
            logger.info("Switch 信息已写入: %s", out_json)
        except Exception as e:
            logger.warning("写入 Switch 信息失败: %s", e)
    return switches


def parse_cs_get(text: str) -> List[Dict[str, object]]:
    """Parse `diagnostics -i 0 cs get` rows into switch + available ports."""
    from comm.crosslink_fun import parse_cs_get as _parse

    return _parse(text)


def _diag_env(diagnostics: Path) -> Dict[str, str]:
    env = os.environ.copy()
    lib_dir = diagnostics.parent / "lib"
    if lib_dir.is_dir():
        prev = env.get("LD_LIBRARY_PATH", "")
        env["LD_LIBRARY_PATH"] = f"{lib_dir}:{prev}".rstrip(":")
    return env


def _diag_call(
    diagnostics: Path,
    args: List[str],
    logger: logging.Logger,
) -> subprocess.CompletedProcess:
    cmd = [str(diagnostics), *args]
    logger.info("diagnostics cmd=%s", " ".join(cmd))
    cp = run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
        cwd=str(diagnostics.parent),
        env=_diag_env(diagnostics),
        timeout=180,
    )
    text = (cp.stdout or "").replace("\r", "")
    err = (cp.stderr or "").replace("\r", "")
    for line in text.splitlines():
        if line.strip():
            logger.info("  %s", line.rstrip())
    for line in err.splitlines():
        if line.strip():
            logger.warning("  %s", line.rstrip())
    if cp.returncode != 0:
        logger.error("diagnostics rc=%s cmd=%s", cp.returncode, " ".join(args))
    return cp


def prepare_fabric(
    logger: logging.Logger,
    *,
    diag_zip: str,
    extract_base: Path,
    crosslink_json: str = "",
    crosslink: Optional[List[int]] = None,
    out_json: Optional[Path] = None,
) -> bool:
    """开跑前 `cs get` 打印可用口。给出 auto / json / 6 个参数时才设置。

    未要求设置时，查看失败只告警并返回 True。要求设置但失败时返回 False。
    ``port all`` 已有 F-USP/F-DSP 时不再 ``cs clear`` / ``cs set``。
    ``crosslink_json == "auto"``：按 cs get 自动选两片各一口。
    """
    from comm.crosslink_fun import auto_cs_set_six, fabric_is_set

    nums = [int(n) for n in (crosslink or [])]
    want_auto = str(crosslink_json or "").strip().lower() == "auto"
    want_set = want_auto or bool(nums) or bool(str(crosslink_json or "").strip())
    record: Dict[str, object] = {
        "action": "set" if want_set else "show",
        "crosslink_json": "" if want_auto else crosslink_json,
        "crosslink": nums,
        "auto": want_auto,
        "available": [],
        "ok": False,
    }

    def _finish(ok: bool) -> bool:
        record["ok"] = ok
        if out_json is not None:
            try:
                write_json(out_json, record)
            except Exception as exc:
                logger.warning("写入 fabric 结果失败: %s", exc)
        return ok

    zip_path = Path(diag_zip).expanduser() if diag_zip else Path()
    try:
        diagnostics = ensure_diagnostics(zip_path, extract_base, logger)
    except Exception as exc:
        logger.error("fabric 准备 diagnostics 失败: %s", exc)
        return _finish(not want_set)

    if want_set and fabric_is_set(logger, str(diagnostics), local=True):
        logger.info("fabric already set; skip cs set")
        logger.info("================================================")
        record["action"] = "keep"
        return _finish(True)

    logger.info("========== Fabric (diagnostics cs get) ==========")
    get_cp = _diag_call(diagnostics, ["-i", "0", "cs", "get"], logger)
    available = parse_cs_get((get_cp.stdout or "") + "\n" + (get_cp.stderr or ""))
    record["available"] = available
    if get_cp.returncode != 0:
        logger.error("cs get 失败")
        return _finish(not want_set)
    if not available:
        logger.warning("cs get 未解析到可用口，原始输出见上方日志")
    else:
        logger.info("可用 fabric 口（clock 0=SYS_CLK，1~7=STATION0~6）:")
        for row in available:
            ports = row.get("ports") or []
            labels = ", ".join(str(p.get("label")) for p in ports) if isinstance(ports, list) else ""
            logger.info(
                "  Switch %s nvme=%s pci=%s 可用口: %s",
                row.get("index"),
                row.get("nvme"),
                row.get("pci"),
                labels or "(无)",
            )
    if not want_set:
        logger.info("不设置 fabric")
        logger.info("================================================")
        return _finish(True)

    if want_auto:
        six = auto_cs_set_six((get_cp.stdout or "") + "\n" + (get_cp.stderr or ""))
        if not six:
            logger.error("crosslink=auto 失败：cs get 需要至少两片 Switch 且各有空闲口")
            return _finish(False)
        nums = [int(n) for n in six]
        record["crosslink"] = nums
        set_args = ["-i", "0", "cs", "set", *six]
        logger.info("按 auto 设置 fabric: %s", " ".join(six))
    elif crosslink_json:
        cfg_path = Path(crosslink_json).expanduser()
        if not cfg_path.is_file():
            logger.error("crosslink.json 不存在: %s", cfg_path)
            return _finish(False)
        set_args = ["-i", "0", "cs", "set", str(cfg_path.resolve())]
        logger.info("按 crosslink.json 设置 fabric: %s", cfg_path.resolve())
    else:
        if len(nums) != 6:
            logger.error("crosslink 参数必须是 6 个整数，得到 %s", nums)
            return _finish(False)
        set_args = ["-i", "0", "cs", "set", *[str(n) for n in nums]]
        logger.info(
            "按参数设置 fabric: usp sw=%s port=%s clk=%s, dsp sw=%s port=%s clk=%s",
            nums[0], nums[1], nums[2], nums[3], nums[4], nums[5],
        )

    # 未设置时直接 cs set，与共用 fabric 路径一致。已设置已在前面跳过。
    set_cp = _diag_call(diagnostics, set_args, logger)
    linked_cp = _diag_call(diagnostics, ["-i", "0", "cslinkedinfo"], logger)
    record["linkedinfo"] = ((linked_cp.stdout or "") + (linked_cp.stderr or "")).strip()
    logger.info("================================================")
    from comm.crosslink_fun import cs_set_failure_reason

    reason = cs_set_failure_reason(
        set_cp.returncode, "%s\n%s" % (set_cp.stdout or "", set_cp.stderr or ""),
    )
    if reason:
        logger.error("cs set 失败: %s", reason)
        return _finish(False)
    from comm.crosslink_fun import confirm_fabric_applied

    try:
        confirm_fabric_applied(
            logger, str(diagnostics), local=True,
            spec=" ".join(str(n) for n in nums) if nums else str(crosslink_json or ""),
        )
    except Exception as exc:
        logger.error("cs set 后 fabric 未就绪: %s", exc)
        return _finish(False)
    return _finish(True)


_PVT_TS_RE = re.compile(
    r"PVT\[(\d+)\]\s*,\s*TS\[(\d+)\]\s+\S+\s+--\s+(-?\d+(?:\.\d+)?)"
)
_PVT_MAX_TS_RE = re.compile(r"(?im)^\s*Max TS\s+(-?\d+(?:\.\d+)?)")
_CLK_RE = re.compile(
    r"(?im)^\s*(CPU|APB|XBAR)_CLK_SEL_BIT\b.*?(\d+(?:\.\d+)?)\s*MHz"
)


def parse_switch_pvt(text: str) -> Dict[str, str]:
    """Parse `pvt getall` TS lines, then legacy Temp=/Tj patterns."""
    fields: Dict[str, str] = {}
    for m in _PVT_TS_RE.finditer(text or ""):
        fields["pvt%s_ts%s" % (m.group(1), m.group(2))] = m.group(3)
    m = _PVT_MAX_TS_RE.search(text or "")
    if m:
        fields["max_ts"] = m.group(1)
    if fields:
        return fields
    # Common patterns: Temp=45.0 / temperature: 45 / Junction Temp 45C
    for m in re.finditer(
        r"(?i)((?:junction|die|local|remote|switch)?\s*temp(?:erature)?)\s*[:=]?\s*(-?\d+(?:\.\d+)?)\s*°?C?",
        text or "",
    ):
        key = re.sub(r"\s+", "_", m.group(1).strip().lower())
        fields[key] = m.group(2)
    if not fields:
        for m in re.finditer(r"(?i)\b(Tj|Ts|Td)\b\s*[:=]?\s*(-?\d+(?:\.\d+)?)", text or ""):
            fields[m.group(1)] = m.group(2)
    return fields


def parse_switch_clocks(text: str) -> Dict[str, float]:
    """Parse sysinfo CLK_SEL lines into cpu/apb/xbar MHz."""
    clocks: Dict[str, float] = {}
    for m in _CLK_RE.finditer(text or ""):
        clocks[m.group(1).lower()] = float(m.group(2))
    return clocks


def clock_drop_messages(
    index: str,
    name: str,
    baseline: Dict[str, float],
    current: Dict[str, float],
) -> List[str]:
    """Return record-only texts when a clock is below the first successful sample.

    The first sample is the baseline. Debug builds may start at a frequency other
    than the usual 1200MHz XBAR clock; that starting value is accepted as-is.
    """
    msgs: List[str] = []
    for key, base in sorted(baseline.items()):
        cur = current.get(key)
        if cur is None:
            continue
        if float(cur) + 1e-6 < float(base):
            msgs.append(
                "SW clock anomaly index=%s name=%s %s %.0fMHz -> %.0fMHz "
                "(below first sample %.0fMHz; record only)"
                % (index, name or "-", key, float(base), float(cur), float(base))
            )
    return msgs


def _run_diag_cmd(diagnostics: Path, args: List[str]) -> Tuple[int, str]:
    try:
        cp = run(
            [str(diagnostics), *args],
            capture_output=True,
            text=True,
            check=False,
            cwd=str(diagnostics.parent),
            timeout=20,
        )
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    except Exception as e:
        return 1, str(e)
    text = (cp.stdout or "") + "\n" + (cp.stderr or "")
    return int(cp.returncode), text


def read_switch_pvt(
    diagnostics: Path,
    *,
    index: int = 0,
    logger: Optional[logging.Logger] = None,
) -> Tuple[str, Dict[str, str]]:
    """Run `diagnostics -i N pvt getall` and extract TS temperatures.

    Falls back to `pvt` when getall is unsupported or yields no temperature.
    """
    rc, text = _run_diag_cmd(diagnostics, ["-i", str(index), "pvt", "getall"])
    fields = parse_switch_pvt(text)
    if rc != 0 or not fields:
        if logger and rc != 0:
            logger.warning("diagnostics -i %s pvt getall rc=%s", index, rc)
        rc2, text2 = _run_diag_cmd(diagnostics, ["-i", str(index), "pvt"])
        fields2 = parse_switch_pvt(text2)
        if fields2 or not fields:
            if rc2 != 0 and logger:
                logger.warning("diagnostics -i %s pvt rc=%s", index, rc2)
            if fields2:
                return text2, fields2
            if not fields:
                return text2 or text, fields2
    return text, fields


def read_switch_sysinfo(
    diagnostics: Path,
    *,
    index: int = 0,
    logger: Optional[logging.Logger] = None,
) -> Tuple[str, Dict[str, float]]:
    """Run `diagnostics -i N sysinfo` and parse CPU/APB/XBAR MHz."""
    rc, text = _run_diag_cmd(diagnostics, ["-i", str(index), "sysinfo"])
    if rc != 0 and logger:
        logger.warning("diagnostics -i %s sysinfo rc=%s", index, rc)
    return text, parse_switch_clocks(text)


def resolve_switch_indices(
    diagnostics: Path,
    selector,
    *,
    logger: Optional[logging.Logger] = None,
) -> List[Dict[str, str]]:
    """Resolve switch_diag_index selector to switch info list.

    selector:
      - None / "" / "all" -> all from diagnostics --list
      - int / "0" -> single index
      - "0,1" / [0, 1] -> multiple indices
    Falls back to [{"index": "0", ...}] if --list empty but selector is numeric.
    """
    listed = list_switches(diagnostics, logger=logger)

    def _want_indices() -> Optional[List[int]]:
        if selector is None:
            return None
        if isinstance(selector, bool):
            return None
        if isinstance(selector, int):
            return [int(selector)]
        if isinstance(selector, (list, tuple)):
            if not selector:
                return None
            return [int(x) for x in selector]
        s = str(selector).strip().lower()
        if not s or s in ("all", "*", "auto"):
            return None
        parts = re.split(r"[,\s]+", s)
        return [int(p) for p in parts if p != ""]

    want = _want_indices()
    if want is None:
        if listed:
            return listed
        if logger:
            logger.warning("diagnostics --list 为空，回退 index=0")
        return [{"index": "0", "name": "unknown", "pci": "", "nvme": "", "switch_id": "0"}]

    by_idx = {int(sw["index"]): sw for sw in listed}
    out: List[Dict[str, str]] = []
    for idx in want:
        if idx in by_idx:
            out.append(by_idx[idx])
        else:
            if logger:
                logger.warning("switch index=%s 不在 diagnostics --list 中，仍尝试采温", idx)
            out.append({"index": str(idx), "name": "unknown", "pci": "", "nvme": "", "switch_id": str(idx)})
    return out


def split_patterns(pattern: str) -> List[str]:
    if not pattern:
        return []
    parts = re.split(r"[|,]", pattern)
    return [p.strip() for p in parts if p.strip()]


def contains_any(text: str, patterns: List[str]) -> bool:
    low = text.lower()
    for p in patterns:
        if p.lower() in low:
            return True
    return False


def write_dmesg_marker(marker: str, logger: logging.Logger) -> bool:
    try:
        with open("/dev/kmsg", "w", encoding="utf-8", errors="ignore") as f:
            f.write(f"{marker}\n")
        logger.info("dmesg marker written: %s", marker)
        return True
    except Exception as e:
        logger.warning("dmesg marker write failed: %s", e)
        return False


def dmesg_find_after_marker(marker: str, patterns: List[str]) -> str:
    cp = run(["dmesg"], capture_output=True, text=True, check=False, timeout=30)
    lines = (cp.stdout or "").splitlines()
    if marker:
        idx = -1
        for i, line in enumerate(lines):
            if marker in line:
                idx = i
        if idx >= 0:
            lines = lines[idx + 1 :]
    for line in reversed(lines[-20000:]):
        if contains_any(line, patterns):
            return line.strip()
    return ""


def sync_nccl_gpu_count(cmd: str, gpu_count: int) -> str:
    """Ensure nccl-tests -g matches gpu_count when applicable."""
    try:
        tokens = shlex.split(cmd or "")
    except Exception:
        return cmd
    if not tokens:
        return cmd
    is_nccl = any(("all_reduce_perf" in t) or ("alltoall_perf" in t) or ("nccl-tests" in t) for t in tokens)
    if not is_nccl:
        return cmd
    desired = max(1, int(gpu_count))
    out: List[str] = []
    i = 0
    has_g = False
    while i < len(tokens):
        t = tokens[i]
        if t in ("-g", "--gpus", "--ngpus"):
            has_g = True
            out.extend([t, str(desired)])
            i += 2 if i + 1 < len(tokens) else 1
            continue
        if t.startswith("-g") and t[2:].isdigit():
            has_g = True
            out.extend(["-g", str(desired)])
            i += 1
            continue
        out.append(t)
        i += 1
    if not has_g:
        out.extend(["-g", str(desired)])
    return " ".join(shlex.quote(x) for x in out)
