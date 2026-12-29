#!/usr/bin/env python3
"""AI 服务器模拟 workload 编排器（8×GPU / 双 Switch / 无 Fabric）。

按画像并行拉起 NCCL / P2P / nvbandwidth / gpu_burn 等路径，
全程监控掉卡与 dmesg，结束后写 RESULT.txt。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


HERE = Path(__file__).resolve().parent
DEFAULT_TOOLS = HERE / "tools_config.json"
DEFAULT_PROFILES = HERE / "profiles.json"
DMESG_PAT = re.compile(
    r"GPU has fallen off the bus|Xid|RmInitAdapter failed|rm_init_adapter|NVRM: Xid",
    re.I,
)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _ts() -> str:
    try:
        from comm.logger import run_stamp
        return run_stamp()
    except Exception:
        return datetime.now().strftime("%Y%m%d%H%M%S")


def _load_json(path: Path) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _detect_gpu_count() -> int:
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "-L"], text=True, stderr=subprocess.DEVNULL, timeout=20
        )
        return len([ln for ln in out.splitlines() if ln.strip().startswith("GPU ")])
    except Exception:
        return 0


def _resolve_tool(cfg: Dict[str, Any], key: str, env: str = "") -> str:
    if env and os.environ.get(env):
        return os.environ[env]
    raw = str(cfg.get(key) or "").strip()
    if not raw:
        return ""
    if os.path.isabs(raw) or os.sep in raw:
        return raw
    try:
        root = HERE.parent.parent  # reboot project root (…/lt_stress/ai_workload → …/)
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from comm.tool_resolve import expand_tool_field
        prefer = "path" if key in ("nccl_tests_dir", "nccl_home") else "binary"
        return expand_tool_field(raw, prefer=prefer)
    except Exception:
        return raw


def _gpus_csv(topo: Dict[str, Any], name: str) -> str:
    ids = topo.get(name)
    if ids is None:
        raise KeyError("topology 缺少组: %s" % name)
    return ",".join(str(int(x)) for x in ids)


def _write_marker(tag: str) -> None:
    try:
        with open("/dev/kmsg", "w") as f:
            f.write("ai_workload marker %s %s\n" % (tag, _now()))
    except Exception:
        pass


def _dmesg_since_boot() -> str:
    try:
        return subprocess.check_output(["dmesg", "-T"], text=True, stderr=subprocess.DEVNULL, timeout=30)
    except Exception:
        try:
            return subprocess.check_output(["dmesg"], text=True, stderr=subprocess.DEVNULL, timeout=30)
        except Exception:
            return ""


@dataclass
class LaneProc:
    name: str
    popen: subprocess.Popen
    log_path: Path
    continuous: bool
    restarts: int = 0
    last_rc: Optional[int] = None
    tee_thread: Optional[threading.Thread] = None
    log_fh: Any = None


@dataclass
class RunState:
    stop: threading.Event = field(default_factory=threading.Event)
    errors: List[str] = field(default_factory=list)
    busbw_samples: List[float] = field(default_factory=list)
    gpu_baseline: int = 0


class WorkloadRunner:
    def __init__(
        self,
        tools: Dict[str, Any],
        profiles: Dict[str, Any],
        log_root: Path,
        dry_run: bool = False,
    ) -> None:
        self.tools = tools
        self.profiles = profiles.get("profiles") or {}
        self.log_root = log_root
        self.dry_run = dry_run
        self.topo = tools.get("topology") or {}
        self.state = RunState()
        self._lock = threading.Lock()
        self.session_dir: Optional[Path] = None
        self.logger_path: Optional[Path] = None
        # suite 级中止（SIGINT / 掉卡）；与单 profile 的 state.stop 分离，避免一步结束后套件提前退出
        self.abort = threading.Event()

    def log(self, msg: str, level: str = "INFO") -> None:
        line = "[%s] %s - %s" % (level, _now(), msg)
        print(line, flush=True)
        if self.logger_path:
            with open(self.logger_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")

    def _session_setup(self, profile_name: str, parent: Optional[Path] = None) -> Path:
        if parent is not None:
            d = parent / "steps" / profile_name
        else:
            d = self.log_root / ("%s_%s" % (_ts(), profile_name))
        d.mkdir(parents=True, exist_ok=True)
        (d / "lanes").mkdir(exist_ok=True)
        self.session_dir = d
        self.logger_path = d / "runner.log"
        return d

    def _tool_path(self, kind: str, binary: str = "") -> str:
        env_map = {
            "all_reduce_perf": "ALL_REDUCE_PERF",
            "alltoall_perf": "ALLTOALL_PERF",
            "sendrecv_perf": "SENDRECV_PERF",
            "p2p": "CUDA_SAMPLES_P2P",
            "nvbandwidth": "NVBANDWIDTH",
            "gpu_burn": "GPU_BURN",
        }
        if kind == "nccl":
            key = binary or "all_reduce_perf"
            p = _resolve_tool(self.tools, key, env_map.get(key, ""))
            if not p:
                base = os.environ.get("NCCL_TESTS_DIR") or self.tools.get("nccl_tests_dir") or ""
                p = str(Path(base) / key) if base else ""
            return p
        if kind == "p2p":
            return _resolve_tool(self.tools, "p2p_test", "CUDA_SAMPLES_P2P")
        if kind == "nvbandwidth":
            return _resolve_tool(self.tools, "nvbandwidth", "NVBANDWIDTH")
        if kind == "burn":
            return _resolve_tool(self.tools, "gpu_burn", "GPU_BURN")
        return ""

    def _build_lane_cmd(self, lane: Dict[str, Any], duration_s: int) -> Tuple[List[str], Dict[str, str], bool]:
        kind = lane["kind"]
        gpus_key = lane.get("gpus") or "all8"
        gpus = _gpus_csv(self.topo, gpus_key)
        env = os.environ.copy()
        env["CUDA_VISIBLE_DEVICES"] = gpus
        continuous = bool(lane.get("continuous", True))
        nlevel = str(self.tools.get("nccl_p2p_level") or "SYS")

        if kind == "nccl":
            binary = lane.get("binary") or "all_reduce_perf"
            path = self._tool_path("nccl", binary)
            if not path:
                raise FileNotFoundError("未配置 NCCL 工具: %s" % binary)
            ngpu = len(gpus.split(","))
            extra = list(lane.get("extra") or [])
            # -n 0 表示工具内无限；编排器按时长杀进程
            cmd = [path, "-g", str(ngpu)] + extra
            env["NCCL_P2P_LEVEL"] = env.get("NCCL_P2P_LEVEL") or nlevel
            for k, v in (lane.get("env") or {}).items():
                env[str(k)] = str(v)
            return cmd, env, continuous

        if kind == "p2p":
            path = self._tool_path("p2p")
            if not path:
                raise FileNotFoundError("未配置 p2pBandwidthLatencyTest")
            for k, v in (lane.get("env") or {}).items():
                env[str(k)] = str(v)
            return [path], env, continuous

        if kind == "nvbandwidth":
            path = self._tool_path("nvbandwidth")
            if not path:
                raise FileNotFoundError("未配置 nvbandwidth")
            args = list(lane.get("args") or ["-t", "device_to_device_memcpy_write_ce", "-b", "512"])
            for k, v in (lane.get("env") or {}).items():
                env[str(k)] = str(v)
            return [path] + args, env, continuous

        if kind == "burn":
            path = self._tool_path("burn")
            if not path:
                raise FileNotFoundError("未配置 gpu_burn")
            # gpu_burn 参数为秒；continuous 时按窗口重拉
            # 与 NCCL 同卡共存时必须限显存（默认 90% 会 DIED）
            secs = max(30, int(duration_s) if not continuous else min(int(duration_s), 3600))
            extra = list(lane.get("extra") or lane.get("args") or ["-m", "20%"])
            for k, v in (lane.get("env") or {}).items():
                env[str(k)] = str(v)
            # compare.ptx 与二进制同目录
            env["PWD"] = str(Path(path).resolve().parent)
            return [path] + extra + [str(secs)], env, continuous

        raise ValueError("未知 lane.kind=%s" % kind)

    def _parse_busbw(self, text: str) -> None:
        # 仅匹配 nccl-tests 数据行：size count type redop root time algbw busbw ...
        # 避免把 P2P 矩阵数字误当成 busbw
        row = re.compile(
            r"^\s*\d+\s+\d+\s+"
            r"(?:float|half|double|int8|uint8|int32|int64|bfloat16)\s+"
            r"\S+\s+\S+\s+"
            r"[\d.eE+-]+\s+[\d.eE+-]+\s+([\d.eE+-]+)",
            re.I,
        )
        for ln in text.splitlines():
            m = row.match(ln)
            if m:
                try:
                    self.state.busbw_samples.append(float(m.group(1)))
                except ValueError:
                    pass

    def _tee_lane_output(self, name: str, pipe: Any, log_fh: Any) -> None:
        """工具输出同时写入 lane 日志并打印到终端（带 lane 前缀）。"""
        prefix = "[%s] " % name
        try:
            for line in iter(pipe.readline, ""):
                if line == "":
                    break
                try:
                    log_fh.write(line)
                    log_fh.flush()
                except Exception:
                    pass
                try:
                    with self._lock:
                        sys.stdout.write(prefix + line)
                        if not line.endswith("\n"):
                            sys.stdout.write("\n")
                        sys.stdout.flush()
                except Exception:
                    pass
                try:
                    self._parse_busbw(line)
                except Exception:
                    pass
        finally:
            try:
                pipe.close()
            except Exception:
                pass

    def _spawn(self, name: str, cmd: List[str], env: Dict[str, str], log_path: Path) -> LaneProc:
        self.log(
            "启动 lane=%s cmd=%s CUDA_VISIBLE_DEVICES=%s extra_env=%s"
            % (
                name,
                " ".join(cmd),
                env.get("CUDA_VISIBLE_DEVICES"),
                {k: env[k] for k in ("NCCL_P2P_DISABLE", "NCCL_PROTO", "NCCL_P2P_LEVEL") if k in env},
            )
        )
        lf = open(log_path, "a", encoding="utf-8", buffering=1)
        lf.write("\n===== start %s =====\ncmd=%s\nenv CUDA_VISIBLE_DEVICES=%s\n" % (_now(), cmd, env.get("CUDA_VISIBLE_DEVICES")))
        lf.flush()
        cwd = str(HERE)
        # gpu_burn 需在含 compare.ptx 的目录启动
        try:
            if Path(cmd[0]).name == "gpu_burn":
                cwd = str(Path(cmd[0]).resolve().parent)
        except Exception:
            pass
        popen = subprocess.Popen(
            cmd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            cwd=cwd,
            preexec_fn=os.setsid,
            text=True,
            bufsize=1,
        )
        th = threading.Thread(
            target=self._tee_lane_output,
            args=(name, popen.stdout, lf),
            name="tee-%s" % name,
            daemon=True,
        )
        th.start()
        return LaneProc(
            name=name, popen=popen, log_path=log_path, continuous=True,
            tee_thread=th, log_fh=lf,
        )

    def _terminate(self, lp: LaneProc) -> None:
        try:
            os.killpg(os.getpgid(lp.popen.pid), signal.SIGTERM)
        except Exception:
            try:
                lp.popen.terminate()
            except Exception:
                pass
        try:
            lp.popen.wait(timeout=8)
        except Exception:
            try:
                os.killpg(os.getpgid(lp.popen.pid), signal.SIGKILL)
            except Exception:
                try:
                    lp.popen.kill()
                except Exception:
                    pass
        if lp.tee_thread is not None:
            lp.tee_thread.join(timeout=2.0)
        if lp.log_fh is not None:
            try:
                lp.log_fh.close()
            except Exception:
                pass
            lp.log_fh = None

    def _monitor_gpus(self, interval_s: float = 15.0) -> None:
        while not self.state.stop.wait(interval_s):
            if self.abort.is_set():
                return
            n = _detect_gpu_count()
            if self.state.gpu_baseline and n < self.state.gpu_baseline:
                msg = "GPU 掉卡: baseline=%s now=%s" % (self.state.gpu_baseline, n)
                self.log(msg, "ERROR")
                with self._lock:
                    self.state.errors.append(msg)
                self.state.stop.set()
                self.abort.set()
                return

    def run_profile(
        self,
        name: str,
        duration_override: Optional[int] = None,
        session_parent: Optional[Path] = None,
    ) -> int:
        if name not in self.profiles:
            self.log("未知 profile: %s；可选: %s" % (name, ", ".join(sorted(self.profiles))), "ERROR")
            return 2
        prof = self.profiles[name]
        if prof.get("layer") == "suite":
            return self.run_suite(name, duration_override, session_parent=session_parent)

        duration_s = int(duration_override if duration_override is not None else prof.get("duration_s") or 600)
        session = self._session_setup(name, parent=session_parent)
        self.log("===== profile=%s title=%s duration=%ss =====" % (name, prof.get("title"), duration_s))
        self.log("goal: %s" % prof.get("goal", ""))
        with open(session / "profile.json", "w", encoding="utf-8") as f:
            json.dump({"name": name, "profile": prof, "tools": self.tools}, f, indent=2, ensure_ascii=False)

        self.state = RunState(gpu_baseline=_detect_gpu_count())
        if self.state.gpu_baseline <= 0 and not self.dry_run:
            self.log("未检测到 GPU（nvidia-smi -L）", "ERROR")
            return 1
        self.log("GPU baseline count=%s" % self.state.gpu_baseline)
        _write_marker("start_%s" % name)
        dmesg_before = _dmesg_since_boot()

        if self.dry_run:
            for lane in prof.get("lanes") or []:
                try:
                    cmd, env, cont = self._build_lane_cmd(lane, duration_s)
                    extra = {k: env[k] for k in ("NCCL_P2P_DISABLE", "NCCL_PROTO", "NCCL_P2P_LEVEL") if k in env}
                    self.log("[dry-run] lane=%s continuous=%s cmd=%s CVD=%s extra_env=%s" % (
                        lane.get("name"), cont, " ".join(cmd), env.get("CUDA_VISIBLE_DEVICES"), extra))
                except Exception as e:
                    self.log("[dry-run] lane=%s 构建失败: %s" % (lane.get("name"), e), "WARN")
            self._write_result(session, name, "DRY_RUN", [])
            return 0

        # 工具存在性（optional_tools 可缺失）
        pass_cfg = prof.get("pass") or {}
        optional = set(pass_cfg.get("optional_tools") or [])
        missing = []
        for lane in prof.get("lanes") or []:
            kind = lane["kind"]
            binary = lane.get("binary") or ""
            lane_name = str(lane.get("name") or kind)
            if kind == "nccl":
                path = self._tool_path("nccl", binary or "all_reduce_perf")
                opt_keys = {lane_name, kind, binary or "all_reduce", "all_reduce", "alltoall"}
            elif kind == "p2p":
                path = self._tool_path("p2p")
                opt_keys = {lane_name, kind, "p2p"}
            elif kind == "nvbandwidth":
                path = self._tool_path("nvbandwidth")
                opt_keys = {lane_name, kind, "nvbandwidth"}
            elif kind == "burn":
                path = self._tool_path("burn")
                opt_keys = {lane_name, kind, "burn"}
            else:
                path, opt_keys = "", {lane_name}
            if not path or not Path(path).exists():
                if opt_keys & optional:
                    self.log("可选工具缺失，跳过 lane=%s path=%s" % (lane_name, path or "empty"), "WARN")
                else:
                    missing.append("%s(%s)" % (lane_name, path or "empty"))
        if missing:
            self.log("工具缺失: %s" % ", ".join(missing), "ERROR")
            self._write_result(session, name, "FAIL", ["missing_tools: " + ",".join(missing)])
            return 1
        lanes: List[LaneProc] = []
        mon = threading.Thread(target=self._monitor_gpus, args=(15.0,), daemon=True)
        mon.start()

        def _start_lane(lane: Dict[str, Any]) -> Optional[LaneProc]:
            try:
                cmd, env, cont = self._build_lane_cmd(lane, duration_s)
            except Exception as e:
                if lane.get("kind") == "nvbandwidth" and "nvbandwidth" in (pass_cfg.get("optional_tools") or []):
                    self.log("跳过可选 lane=%s: %s" % (lane.get("name"), e), "WARN")
                    return None
                with self._lock:
                    self.state.errors.append("build %s: %s" % (lane.get("name"), e))
                self.log("构建 lane 失败: %s" % e, "ERROR")
                return None
            path0 = cmd[0]
            if not Path(path0).exists():
                if lane.get("kind") == "nvbandwidth" and "nvbandwidth" in (pass_cfg.get("optional_tools") or []):
                    self.log("跳过可选 lane=%s（无二进制）" % lane.get("name"), "WARN")
                    return None
                with self._lock:
                    self.state.errors.append("missing binary %s" % path0)
                return None
            log_path = session / "lanes" / ("%s.log" % lane["name"])
            lp = self._spawn(lane["name"], cmd, env, log_path)
            lp.continuous = cont
            return lp

        for lane in prof.get("lanes") or []:
            lp = _start_lane(lane)
            if lp:
                lanes.append(lp)

        if not lanes:
            self.state.stop.set()
            self._write_result(session, name, "FAIL", self.state.errors or ["no_lanes_started"])
            return 1

        deadline = time.time() + duration_s
        lane_defs = {l["name"]: l for l in (prof.get("lanes") or [])}

        try:
            while time.time() < deadline and not self.state.stop.is_set() and not self.abort.is_set():
                for lp in list(lanes):
                    rc = lp.popen.poll()
                    if rc is None:
                        continue
                    # one-shot 已收尾过则跳过，避免每秒重复解析/打日志
                    if (not lp.continuous) and lp.last_rc is not None:
                        continue
                    lp.last_rc = rc
                    if lp.tee_thread is not None:
                        lp.tee_thread.join(timeout=2.0)
                    if lp.log_fh is not None:
                        try:
                            lp.log_fh.close()
                        except Exception:
                            pass
                        lp.log_fh = None
                    try:
                        text = lp.log_path.read_text(encoding="utf-8", errors="ignore")[-8000:]
                        self._parse_busbw(text)
                    except Exception:
                        pass
                    if rc != 0:
                        msg = "lane=%s 异常退出 rc=%s" % (lp.name, rc)
                        self.log(msg, "ERROR")
                        with self._lock:
                            self.state.errors.append(msg)
                        self.state.stop.set()
                        break
                    # 正常结束：continuous 则重拉
                    if lp.continuous and time.time() < deadline and not self.state.stop.is_set() and not self.abort.is_set():
                        lp.restarts += 1
                        self.log("lane=%s 正常结束，重拉(#%s)" % (lp.name, lp.restarts))
                        lane = lane_defs.get(lp.name) or {"name": lp.name, "kind": "nccl", "gpus": "all8"}
                        cmd, env, cont = self._build_lane_cmd(lane, int(deadline - time.time()))
                        new_lp = self._spawn(lp.name, cmd, env, lp.log_path)
                        lp.popen = new_lp.popen
                        lp.tee_thread = new_lp.tee_thread
                        lp.log_fh = new_lp.log_fh
                        lp.continuous = cont
                        lp.last_rc = None
                    elif not lp.continuous:
                        self.log("lane=%s one-shot 完成 rc=0" % lp.name)
                # 全部进程已退出：one-shot 提前结束；continuous 异常未重拉也退出循环
                alive = [x for x in lanes if x.popen.poll() is None]
                if not alive:
                    if lanes and all(not x.continuous for x in lanes):
                        self.log("全部 one-shot lane 已完成，提前结束本 profile")
                    break
                time.sleep(1.0)
        finally:
            # 结束本 profile 监控线程；不要用 abort（abort 留给 suite / SIGINT）
            self.state.stop.set()
            for lp in lanes:
                if lp.popen.poll() is None:
                    self._terminate(lp)
                else:
                    if lp.tee_thread is not None:
                        lp.tee_thread.join(timeout=1.0)
                    if lp.log_fh is not None:
                        try:
                            lp.log_fh.close()
                        except Exception:
                            pass
                        lp.log_fh = None
                try:
                    text = lp.log_path.read_text(encoding="utf-8", errors="ignore")[-8000:]
                    self._parse_busbw(text)
                except Exception:
                    pass

        # 判定
        errors = list(self.state.errors)
        dmesg_after = _dmesg_since_boot()
        if pass_cfg.get("dmesg_clean", True) or pass_cfg.get("no_gpu_drop", True):
            # 只看新增尾部（简化：全量扫关键字并对比长度）
            new_part = dmesg_after[len(dmesg_before):] if dmesg_after.startswith(dmesg_before[:200]) else dmesg_after
            hits = DMESG_PAT.findall(new_part) or DMESG_PAT.findall(dmesg_after[-200000:])
            if hits and pass_cfg.get("dmesg_clean", False):
                errors.append("dmesg_hit: %s" % ",".join(sorted(set(hits))[:8]))
            (session / "dmesg_tail.txt").write_text(dmesg_after[-200000:], encoding="utf-8")

        n_end = _detect_gpu_count()
        if pass_cfg.get("no_gpu_drop", True) and n_end < self.state.gpu_baseline:
            errors.append("gpu_drop end=%s baseline=%s" % (n_end, self.state.gpu_baseline))

        busbw_min = pass_cfg.get("busbw_min_gbs")
        busbw_max = pass_cfg.get("busbw_max_gbs")
        if self.state.busbw_samples:
            best = max(self.state.busbw_samples)
            worst = min(self.state.busbw_samples)
            self.log(
                "NCCL busbw samples=%s min=%.3f max=%.3f GB/s (min_req=%s max_req=%s)"
                % (
                    len(self.state.busbw_samples), worst, best,
                    busbw_min, busbw_max,
                )
            )
            if busbw_min is not None and best < float(busbw_min):
                errors.append("busbw_low max=%.3f < %.3f" % (best, float(busbw_min)))
            if busbw_max is not None and best > float(busbw_max):
                # 关 P2P 对照：若仍很高，说明对照未生效或基线异常
                errors.append(
                    "busbw_high_for_nop2p max=%.3f > %.3f（关P2P应明显变差）"
                    % (best, float(busbw_max))
                )
        elif busbw_min is not None or busbw_max is not None:
            self.log("未解析到 busbw（工具输出格式可能不同），跳过带宽门限", "WARN")

        status = "PASS" if not errors else "FAIL"
        self._write_result(session, name, status, errors)
        self.log("===== 结束 profile=%s %s =====" % (name, status))
        return 0 if status == "PASS" else 1

    def run_suite(
        self,
        name: str,
        duration_override: Optional[int] = None,
        session_parent: Optional[Path] = None,
    ) -> int:
        prof = self.profiles[name]
        seq = list(prof.get("sequence") or [])
        # 嵌套 suite（如 suite_day→suite_baseline）不把父 override 强加给子 suite
        ov = duration_override if duration_override is not None else prof.get("override_duration_s")
        session = self._session_setup(name, parent=session_parent)
        suite_log = self.logger_path
        self.log("===== suite=%s steps=%s =====" % (name, seq))
        self.log("子步骤日志目录: %s/steps/<profile>/" % session)
        results = []
        rc_all = 0
        for step in seq:
            if self.abort.is_set():
                self.log("收到中止信号，停止 suite", "WARN")
                rc_all = rc_all or 130
                break
            self.log("--- suite step: %s ---" % step)
            step_prof = self.profiles.get(step) or {}
            # 子项若是 suite，不传 duration override，用子 suite 自己的配置
            step_ov = None if step_prof.get("layer") == "suite" else (
                int(ov) if ov is not None else None
            )
            rc = self.run_profile(step, step_ov, session_parent=session)
            # 回到套件会话日志，避免子步骤覆盖 logger_path
            self.session_dir = session
            self.logger_path = suite_log
            results.append({"profile": step, "rc": rc, "log": str(session / "steps" / step)})
            if rc != 0:
                rc_all = rc
                break
        (session / "suite_results.json").write_text(
            json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        status = "PASS" if rc_all == 0 else "FAIL"
        self._write_result(session, name, status, [] if rc_all == 0 else ["suite_step_failed"])
        return rc_all

    def _write_result(self, session: Path, name: str, status: str, errors: List[str]) -> None:
        lines = [status, "profile=%s" % name, "time=%s" % _now()]
        if errors:
            lines.append("errors:")
            lines.extend("  - %s" % e for e in errors)
        (session / "RESULT.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.log("RESULT: %s (%s)" % (status, session))


def _list_profiles(profiles: Dict[str, Any]) -> None:
    print("可用 profile：")
    for k, v in sorted((profiles.get("profiles") or {}).items()):
        print("  %-24s [%s] %s" % (k, v.get("layer"), v.get("title")))


def main() -> int:
    ap = argparse.ArgumentParser(description="AI 服务器模拟 workload 编排器")
    ap.add_argument("--tools-config", default=str(DEFAULT_TOOLS))
    ap.add_argument("--profiles", default=str(DEFAULT_PROFILES))
    ap.add_argument("--profile", default="", help="画像名；空则 --list")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--duration", type=int, default=0, help="覆盖画像 duration_s（秒）")
    ap.add_argument("--log-dir", default=str(HERE / "logs"))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    tools = _load_json(Path(args.tools_config))
    profiles = _load_json(Path(args.profiles))
    if args.list or not args.profile:
        _list_profiles(profiles)
        return 0

    stop = {"flag": False}
    runner = WorkloadRunner(tools, profiles, Path(args.log_dir), dry_run=args.dry_run)

    def _sig(_s, _f):
        stop["flag"] = True
        print("\n[WARN] 收到信号，准备停止...", flush=True)
        try:
            runner.abort.set()
            runner.state.stop.set()
        except Exception:
            pass

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)

    def _watch():
        while not stop["flag"] and not runner.abort.is_set():
            time.sleep(0.5)
        if stop["flag"]:
            runner.abort.set()
            runner.state.stop.set()

    threading.Thread(target=_watch, daemon=True).start()
    dur = args.duration if args.duration > 0 else None
    return runner.run_profile(args.profile, dur)


if __name__ == "__main__":
    sys.exit(main())
