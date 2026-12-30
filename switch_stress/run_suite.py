# -*- coding: utf-8 -*-
"""双 Switch、每侧 4 GPU、Fabric 互联的压测入口。

把本目录拷到待测 GPU 服务器后：

    ./run_suite.sh --list
    ./run_suite.sh --priority P0
    ./run_suite.sh --priority P0 --stress 1800
    ./run_suite.sh --priority all
    ./run_suite.sh --case TC-P0-08 --soak 43200

门禁是同一次运行里的相对值。环境变量可改默认比例，见 --list 上方说明和 测试用例.md。
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import os
import queue
import random
import re
import shutil
import subprocess
import sys
import threading
import time

LOG_NAME = "switch_stress"
LOG_FMT = "[%(levelname)s] %(asctime)s [%(name)s] - %(message)s"
LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"
START_BANNER = "=========================================== switch stress test start ============================================"
ITER_BANNER = "======================================================================================"
RESULT_BANNER = "==================================== test result @ {case} ============================================"
SUMMARY_BANNER = "========================================= summary ================================================="
FINAL_SUMMARY_BANNER = "====================================== final run summary =========================================="
BANNER_END = "==================================================================================================="

# 解析/判定原语、阈值常量与结果类型（DUT 单文件部署时退回同目录顶层模块）。
try:
    from switch_stress.suite_parse import *  # noqa: F401,F403
except ImportError:
    from suite_parse import *  # noqa: F401,F403

# 工具发现与 pcie_pattern 构建（已抽出；此处再导出，调用点不变）。
try:
    from switch_stress.tool_paths import *  # noqa: F401,F403
except ImportError:
    from tool_paths import *  # noqa: F401,F403


class FabricCfg(object):
    def __init__(self):
        self.mode = None
        self.links = None


FABRIC = FabricCfg()


def th(name):
    if name == "FABRIC_LINKS" and FABRIC.links is not None:
        return FABRIC.links
    raw = os.environ.get(name, "")
    if raw != "":
        if name == "FABRIC_LINKS":
            return int(raw)
        return float(raw)
    return THRESHOLDS[name]


def apply_fabric(mode, links):
    FABRIC.mode = mode
    FABRIC.links = links


def fabric_label():
    if FABRIC.mode is False:
        return "off"
    if FABRIC.mode is True:
        return "on"
    return "auto"


def _env_group(name, legacy):
    raw = os.environ.get(name, "").strip()
    if not raw:
        raw = os.environ.get(legacy, "").strip()
    return raw


def apply_override(topo):
    a = _env_group("SW_0", "SW_A")
    b = _env_group("SW_1", "SW_B")
    if a and b:
        topo.groups = [
            [int(x) for x in a.split(",") if x.strip() != ""],
            [int(x) for x in b.split(",") if x.strip() != ""],
        ]
        topo.override = True
    else:
        topo.override = False
    return topo


def has_fabric(topo):
    if FABRIC.mode is False:
        return False
    if FABRIC.mode is True:
        return True
    return bool(topo) and topo.cross == "PXB"


def _log_formatter():
    return logging.Formatter(LOG_FMT, datefmt=LOG_DATEFMT)


def setup_run_logger(logdir):
    logger = logging.getLogger(LOG_NAME)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    formatter = _log_formatter()
    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.INFO)
    console.setFormatter(formatter)
    logger.addHandler(console)
    run_log = logging.FileHandler(os.path.join(logdir, "run.log"), encoding="utf-8")
    run_log.setLevel(logging.INFO)
    run_log.setFormatter(formatter)
    logger.addHandler(run_log)
    return logger


def open_case_logger(logdir, case_id):
    logger = logging.getLogger("%s.%s" % (LOG_NAME, case_id))
    logger.setLevel(logging.DEBUG)
    logger.propagate = True
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    case_log = logging.FileHandler(os.path.join(logdir, case_id + ".log"), encoding="utf-8")
    case_log.setLevel(logging.DEBUG)
    case_log.setFormatter(_log_formatter())
    logger.addHandler(case_log)
    return logger


class Ctx(object):
    def __init__(self, args):
        self.args = args
        self.dry = args.dry_run
        self.logdir = ""
        self.case_log = None
        self.pattern = ""
        self.nccl = ""
        self.nvb = ""
        self.topo = None
        self.state = {}
        self.hop = ""
        self.pci_before = {}
        self.xid_before = None
        self.assert_before = None

    def _logger(self):
        return self.case_log or logging.getLogger(LOG_NAME)

    def begin(self, case_id):
        self.hop = ""
        self.end()
        self.case_log = open_case_logger(self.logdir, case_id)

    def end(self):
        if self.case_log is None:
            return
        for handler in list(self.case_log.handlers):
            self.case_log.removeHandler(handler)
            handler.close()
        self.case_log = None

    def _emit(self, level, text):
        logger = self._logger()
        for line in str(text).splitlines() or [""]:
            getattr(logger, level)(line)

    def write(self, text):
        self._emit("debug", text)

    def info(self, text):
        self._emit("info", text)

    def error(self, text):
        self._emit("error", text)


def note(ctx, text):
    ctx.info(text)


def live_line(text, quiet, show_sample=True, hop="", emit=None):
    line = text.rstrip("\n")
    if not line:
        return

    def say(msg, level="info"):
        if emit:
            emit(msg, level)
        else:
            print(msg, flush=True)

    if line.startswith(("CUDA_FAIL ", "PEER_FAIL ", "DATA_MISMATCH ")):
        say("[FAIL] " + line, "error")
        return
    if line.startswith("VERIFY "):
        say("校验通过 " + line.split(" ", 1)[1])
        return
    if line.startswith("PAIR_BEGIN ") or line.startswith("BEGIN ") or line.startswith("DONE "):
        return
    if line.startswith("SAMPLE ") and not show_sample:
        return
    pair = re.match(r"PAIR (\d+)->(\d+) dir=(\S+) GBps=([\d.]+)", line)
    if pair:
        way = "写" if pair.group(3) == "write" else "读"
        body = "GPU%s->GPU%s %s  %s GB/s" % (pair.group(1), pair.group(2), way, pair.group(4))
        say("%s%s" % ((hop + "  ") if hop else "", body))
        return
    sample = re.match(r"SAMPLE wall_GBps=([\d.]+).*fair=([\d.]+)", line)
    if sample:
        body = "采样 %s GB/s  公平 %s" % (sample.group(1), sample.group(2))
        say("%s%s" % ((hop + "  ") if hop else "", body))
        return
    if line.startswith("NCCL_SAMPLE "):
        say("采样 " + line.split(" ", 1)[1])
        return
    if quiet:
        return
    vals = line.split()
    if len(vals) < 8 or not vals[0].isdigit() or vals[2] not in ("float", "half", "int", "double", "bf16"):
        return
    try:
        size = int(float(vals[0]))
        busbw = float(vals[7])
    except ValueError:
        return
    say("NCCL %s  %.2f GB/s" % (human_bytes(size), busbw))


def _kill_timed_out(proc):
    """Kill the timed-out command and any tool it started."""
    try:
        from comm.proc_timeout import kill_process_tree
        kill_process_tree(proc.pid)
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass


def execute(ctx, cmd, timeout, env=None, quiet=False):
    ctx.write("$ " + " ".join(cmd))
    show_sample = "--mode" not in cmd or "matrix" not in cmd
    hop = getattr(ctx, "hop", "")

    def emit(msg, level="info"):
        getattr(ctx, level)(msg)
    env2 = os.environ.copy()
    env2["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
    env2["LC_ALL"] = "C"
    if env:
        env2.update(env)
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env2,
            universal_newlines=True,
            bufsize=1,
        )
    except OSError as ex:
        ctx.write(str(ex))
        emit("启动失败 %s" % ex, "error")
        return 127, str(ex)

    lines = queue.Queue()

    def read_stdout():
        try:
            for line in proc.stdout:
                lines.put(line)
        finally:
            lines.put(None)

    threading.Thread(target=read_stdout, daemon=True).start()
    chunks = []
    started = time.time()
    timed_out = False
    while True:
        remain = timeout - (time.time() - started)
        if remain <= 0:
            timed_out = True
            break
        try:
            line = lines.get(timeout=min(15.0, remain))
        except queue.Empty:
            if proc.poll() is None:
                msg = "等待输出，已运行 %.0f 秒" % (time.time() - started)
                ctx.write(msg.strip())
                emit(msg)
                continue
            try:
                line = lines.get(timeout=2)
            except queue.Empty:
                break
        if line is None:
            break
        chunks.append(line)
        if not quiet:
            ctx.write(line)
            live_line(line, False, show_sample, hop, emit)
    text = "".join(chunks)
    if timed_out:
        _kill_timed_out(proc)
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
        if quiet:
            ctx.write(text)
        ctx.write("TIMEOUT %ss" % timeout)
        emit("TIMEOUT %ss" % timeout, "error")
        return 124, text
    if quiet:
        ctx.write("(完整输出省略，%d 字节)" % len(text))
        for line in text.splitlines():
            live_line(line, True, show_sample, hop, emit)
    remain = max(1.0, timeout - (time.time() - started))
    try:
        code = proc.wait(timeout=remain)
    except subprocess.TimeoutExpired:
        _kill_timed_out(proc)
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
        ctx.write("TIMEOUT %ss" % timeout)
        emit("TIMEOUT %ss" % timeout, "error")
        return 124, text
    return code, text


def nccl_exe(ctx, names):
    if not ctx.nccl:
        return ""
    for name in names:
        path = os.path.join(ctx.nccl, name)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
        # 个别构建产物无执行位，仍可尝试
        if os.path.isfile(path):
            return path
    # PATH 上的短名兜底
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    return ""


def load_topo(ctx):
    if ctx.topo is not None:
        return ctx.topo
    code, out = execute(ctx, ["nvidia-smi", "topo", "-m"], 60)
    if code != 0:
        return None
    topo = parse_topo(out)
    if topo is None:
        return None
    apply_override(topo)
    ctx.topo = topo
    return topo


def need_pattern(ctx):
    if ctx.pattern:
        return None
    return fail("没有 pcie_pattern。在这台机器上安装 nvcc 后执行 ./build_pattern.sh")


def need_groups(ctx):
    topo = load_topo(ctx)
    if not groups_ok(topo):
        shown = [] if topo is None else topo.groups
        return None, fail("分组不是两颗 Switch 各 4 卡，当前 %s。可设置 SW_0 和 SW_1" % shown)
    return topo.groups[0], topo.groups[1], None


def run_pattern(ctx, argv, timeout, check_fair, check_stress):
    err = need_pattern(ctx)
    if err:
        ctx.hop = ""
        return None, err
    nbytes = str(parse_bytes(ctx.args.bytes))
    cmd = [ctx.pattern] + argv + ["--bytes", nbytes]
    try:
        code, out = execute(ctx, cmd, timeout)
    finally:
        ctx.hop = ""
    done, msg = pattern_result(code, out)
    if done is None:
        return None, fail(msg)
    if check_fair and done["kind"] == "concurrent" and done["fair"] < th("RATIO_FAIR"):
        return done, fail("公平性 %.2f 低于 %.2f（最慢 %.2f / 最快 %.2f GB/s）" % (
            done["fair"], th("RATIO_FAIR"), done["flow_min"], done["flow_max"]))
    if check_stress and done["kind"] == "concurrent" and done["agg_med"] > 0:
        floor = th("RATIO_STRESS_MIN") * done["agg_med"]
        if done["agg_min"] < floor:
            return done, fail("采样最低 %.2f GB/s 低于中位 %.2f 的 %.0f%%" % (
                done["agg_min"], done["agg_med"], th("RATIO_STRESS_MIN") * 100))
    return done, None


def check_ce(ctx, gpus, direction, pattern_med):
    if not ctx.nvb:
        return fail("未找到 nvbandwidth，无法核对拷贝引擎")
    test = "device_to_device_memcpy_%s_ce" % direction
    # -b 单位是 MiB，默认 512。用大块和 pcie_pattern 的 256MiB 对拍。
    code, out = execute(
        ctx,
        [ctx.nvb, "-t", test, "-b", "512", "-i", "3"],
        900,
        {"CUDA_VISIBLE_DEVICES": gpu_csv(gpus)},
    )
    if code != 0:
        return fail("nvbandwidth %s 退出码 %s" % (test, code))
    vals = parse_nvb_matrix(out)
    if not vals:
        return fail("nvbandwidth %s 没有解析到带宽" % test)
    med = median(vals)
    gap = spread(med, pattern_med)
    way = "写" if direction == "write" else "读"
    detail = "拷贝引擎%s：nvbandwidth 中位 %.2f GB/s，pcie_pattern %.2f GB/s，相差 %.1f%%" % (
        way, med, pattern_med, gap * 100)
    if pattern_med <= 0:
        return fail(detail)
    # D2D 写过程中 GPU 会降频，竞品 Switch 上也有同样现象。写方向只记录对拍，不按相差比例失败。
    if direction == "write":
        return ok(detail + "；写方向只记录，不按相差比例判定")
    if gap > (1.0 - th("RATIO_PORT")):
        return fail(detail)
    return ok(detail)


def query_links():
    cmd = [
        "nvidia-smi",
        "--query-gpu=index,pcie.link.gen.current,pcie.link.gen.max,pcie.link.width.current,pcie.link.width.max",
        "--format=csv,noheader",
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          universal_newlines=True, timeout=30, env=child_env())
    rows = []
    for line in (proc.stdout or "").splitlines():
        parts = [x.strip() for x in line.split(",")]
        if len(parts) >= 5:
            rows.append(parts)
    return proc.returncode, rows, proc.stdout or ""


def load_and_sample_links(ctx, mode, gpus, seconds):
    err = need_pattern(ctx)
    if err:
        return err, [], ""
    argv = [ctx.pattern, "--mode", mode, "--gpus", gpu_csv(gpus),
            "--seconds", str(seconds), "--sample", "4", "--bytes", "67108864"]
    load_log = os.path.join(ctx.logdir, "load_%s.log" % mode)
    load_fh = open(load_log, "w", encoding="utf-8", newline="\n")
    proc = subprocess.Popen(argv, stdout=load_fh, stderr=subprocess.STDOUT, env=child_env())
    time.sleep(min(4.0, max(2.0, seconds * 0.4)))
    _code, rows, text = query_links()
    ctx.write(text)
    bad, missing = bad_links(rows, set(gpus))
    if bad or missing:
        time.sleep(2.0)
        _code, rows, text = query_links()
        ctx.write(text)
    try:
        proc.wait(timeout=seconds + 90)
    except subprocess.TimeoutExpired:
        _kill_timed_out(proc)
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
        load_fh.close()
        out = open(load_log, encoding="utf-8", errors="replace").read()
        ctx.write(out)
        return fail("加压进程超时"), rows, out
    load_fh.close()
    out = open(load_log, encoding="utf-8", errors="replace").read()
    ctx.write(out)
    if proc.returncode != 0:
        return fail("加压进程退出码 %s" % proc.returncode), rows, out
    return None, rows, out


def base_min(ctx, key_a, key_b):
    a = ctx.state.get(key_a)
    b = ctx.state.get(key_b)
    if a is None or b is None:
        return None
    return min(a, b)


def run_nccl(ctx, exe, gpus, begin, end, iters, timeout, extra=None, quiet=False):
    env = {"CUDA_VISIBLE_DEVICES": gpu_csv(gpus), "NCCL_P2P_LEVEL": "SYS"}
    if extra:
        env.update(extra)
    cmd = [exe, "-b", begin, "-e", end, "-f", "2", "-g", str(len(gpus)), "-n", str(iters), "-c", "1"]
    return execute(ctx, cmd, timeout, env, quiet=quiet)


def nccl_once(ctx, exe, gpus, begin, end, iters, timeout, extra=None):
    code, out = run_nccl(ctx, exe, gpus, begin, end, iters, timeout, extra)
    if code == 124:
        return None, "NCCL 超时"
    if code != 0:
        return None, "NCCL 退出码 %s" % code
    rec = parse_nccl(out)
    if rec is None:
        return None, "NCCL 输出里没有 busbw"
    return rec, ""


def stress_nccl(ctx, exe, gpus, size, seconds):
    samples = []
    deadline = time.time() + seconds
    loops = 0
    while time.time() < deadline and loops < 100000:
        loops += 1
        code, out = run_nccl(ctx, exe, gpus, size, size, 3, 240, quiet=(loops > 2 and loops % 10 != 0))
        if code != 0:
            return None, "第 %d 轮退出码 %s" % (loops, code)
        rec = parse_nccl(out)
        if rec is None:
            return None, "第 %d 轮没有 busbw" % loops
        samples.append(rec["busbw"])
        prefix = (ctx.hop + "  ") if getattr(ctx, "hop", "") else ""
        note(ctx, "%s采样 %.2f GB/s" % (prefix, rec["busbw"]))
    if not samples:
        return None, "没有采样"
    return samples, ""


def case_topo(ctx):
    code, _out = execute(ctx, ["nvidia-smi", "-L"], 30)
    if code != 0:
        return fail("nvidia-smi -L 失败")
    topo = load_topo(ctx)
    if topo is None:
        return fail("解析不到 nvidia-smi topo -m")
    ctx.write("groups=%s cross=%s override=%s" % (topo.groups, topo.cross, topo.override))
    messages = []
    if not groups_ok(topo):
        messages.append("分组不是 4+4，当前 %s" % topo.groups)
    else:
        messages.append("SW-0 %s  SW-1 %s  跨域标记 %s" % (gpu_csv(topo.groups[0]), gpu_csv(topo.groups[1]), topo.cross or "未知"))
    if FABRIC.mode is False:
        messages.append("已指定无 fabric，单流不按同 Switch 带宽考核")
    elif FABRIC.mode is True:
        messages.append("已指定有 fabric，单流按同 Switch 的 %.0f%% 考核" % (th("RATIO_FABRIC_SINGLE") * 100))
    elif topo.cross and not has_fabric(topo):
        messages.append("跨域标记是 %s，没有 fabric，单流不按同 Switch 带宽考核" % topo.cross)
    err = need_pattern(ctx)
    if err:
        messages.append(err.detail)
        return fail("；".join(messages))
    if not groups_ok(topo):
        return fail("；".join(messages))
    gpus = topo.groups[0] + topo.groups[1]
    link_err, rows, _out = load_and_sample_links(ctx, "h2d", gpus, 8)
    if link_err:
        messages.append(link_err.detail)
        return fail("；".join(messages))
    bad, missing = bad_links(rows, set(gpus))
    if missing:
        messages.append("加压时读不到链路 GPU %s" % missing)
    if bad:
        messages.append("加压后未回到最大宽度 " + ", ".join(bad))
    if missing or bad:
        return fail("；".join(messages))
    return ok("；".join(messages))


def case_p2p(ctx):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    bad = []
    for flag in ("r", "w"):
        _code, out = execute(ctx, ["nvidia-smi", "topo", "-p2p", flag], 30)
        matrix = parse_p2p(out)
        if not matrix:
            return fail("解析不到 P2P %s 矩阵" % flag)
        pairs = []
        for group in groups:
            for i in group:
                for j in group:
                    if i != j:
                        pairs.append((i, j))
        for i in groups[0]:
            for j in groups[1]:
                pairs.append((i, j))
                pairs.append((j, i))
        for i, j in pairs:
            tok = matrix.get((i, j), "缺失")
            if tok != "OK":
                bad.append("%s GPU%d->GPU%d %s" % (flag, i, j, tok))
    if bad:
        shown = "，".join(bad[:12])
        if len(bad) > 12:
            shown += " 等 %d 对" % len(bad)
        return fail(shown)
    return ok("SW-0 内部、SW-1 内部和跨 SW 的读写 P2P 都是 OK")


def _groups_or_err(ctx, topo):
    if not groups_ok(topo):
        shown = [] if topo is None else topo.groups
        return None, fail("分组不可用 %s" % shown)
    return topo.groups, None


def case_matrix(ctx, index, direction, state_key):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    gpus = groups[index]
    side = sw_name(index)
    way = "写" if direction == "write" else "读"
    ctx.hop = "同 %s" % side
    note(ctx, "开始 同 %s %s  GPU %s" % (side, way, gpu_csv(gpus)))
    timeout = MATRIX_SEC * len(gpus) * (len(gpus) - 1) + 240
    done, err = run_pattern(
        ctx,
        ["--mode", "matrix", "--gpus", gpu_csv(gpus), "--dir", direction,
         "--seconds", str(MATRIX_SEC), "--sample", str(MATRIX_SEC)],
        timeout,
        False,
        False,
    )
    if err:
        return err
    if done["fair"] < th("RATIO_PORT"):
        return fail("口间离散 %.2f，最低 %.2f 最高 %.2f GB/s" % (done["fair"], done["flow_min"], done["flow_max"]))
    ctx.state[state_key] = done["agg_med"]
    note(ctx, "核对 同 %s %s 拷贝引擎" % (side, way))
    ce = check_ce(ctx, gpus, direction, done["agg_med"])
    detail = "同 %s %s 中位 %.2f GB/s，最低 %.2f，最高 %.2f；%s" % (
        side, way, done["agg_med"], done["flow_min"], done["flow_max"], ce.detail)
    if ce.status != "PASS":
        return fail(detail)
    return ok(detail)


def case_symmetry(ctx):
    a = ctx.state.get("swa_write")
    b = ctx.state.get("swb_write")
    if a is None or b is None:
        return fail("缺少两颗 Switch 的写基线")
    gap = spread(a, b)
    detail = "SW-0 %.2f GB/s，SW-1 %.2f GB/s，相差 %.1f%%" % (a, b, gap * 100)
    ra = ctx.state.get("swa_read")
    rb = ctx.state.get("swb_read")
    if ra is not None and rb is not None:
        detail += "；读方向相差 %.1f%%" % (spread(ra, rb) * 100)
    if gap > th("RATIO_SYMMETRY"):
        return fail(detail)
    return ok(detail)


def case_alltoall_sw(ctx, index):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    exe = nccl_exe(ctx, ["alltoall_perf", "all_to_all_perf"])
    if not exe:
        return fail("未找到 alltoall_perf，设置 NCCL_HOME")
    side = sw_name(index)
    key = "alltoall_0" if index == 0 else "alltoall_1"
    ctx.hop = "同 %s" % side
    note(ctx, "开始 同 %s Alltoall  GPU %s" % (side, gpu_csv(groups[index])))
    rec, msg = nccl_once(ctx, exe, groups[index], "8M", "256M", 10, 600)
    ctx.hop = ""
    if rec is None:
        return fail(msg)
    ctx.state[key] = rec["busbw"]
    detail = "同 %s Alltoall busbw %.2f GB/s（%d 字节）" % (side, rec["busbw"], rec["size"])
    if index == 1 and ctx.state.get("alltoall_0"):
        gap = spread(ctx.state["alltoall_0"], rec["busbw"])
        detail += "，与 SW-0 相差 %.1f%%" % (gap * 100)
        if gap > th("RATIO_SYMMETRY"):
            return fail(detail)
    if rec["busbw"] <= 0:
        return fail(detail)
    return ok(detail)


def pick_same_switch_incast(gpus, rng=None):
    chooser = rng if rng is not None else random
    gpus = list(gpus)
    dst = chooser.choice(gpus)
    srcs = [g for g in gpus if g != dst]
    return srcs, dst


def case_incast(ctx, index, cross):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    if cross:
        srcs = groups[0]
        dst = groups[1][0]
        base = ctx.state.get("fabric_write")
        base_name = "跨 SW 单流"
        ctx.hop = "跨 SW-0→SW-1"
        note(ctx, "开始 跨 SW-0→SW-1 四打一  GPU %s -> GPU%d" % (gpu_csv(srcs), dst))
    else:
        srcs, dst = pick_same_switch_incast(groups[index])
        key = "swa_write" if index == 0 else "swb_write"
        base = ctx.state.get(key)
        side = sw_name(index)
        base_name = "同 %s 写中位" % side
        ctx.hop = "同 %s" % side
        note(ctx, "开始 同 %s 三打一  GPU %s -> GPU%d" % (side, gpu_csv(srcs), dst))
    if base is None:
        return fail("缺少%s基线" % base_name)
    sec = ctx.args.stress if ctx.args.stress else 20
    done, err = run_pattern(
        ctx,
        ["--mode", "incast", "--src", gpu_csv(srcs), "--dst", str(dst),
         "--seconds", str(sec), "--sample", "5"],
        sec + 180,
        True,
        True,
    )
    if err:
        return err
    floor = th("RATIO_INCAST") * base
    detail = "%s  GPU %s -> GPU%d 聚合 %.2f GB/s，门禁 %.2f（%.0f%% x %s %.2f），公平性 %.2f" % (
        "跨 SW-0→SW-1" if cross else ("同 %s" % sw_name(index)),
        gpu_csv(srcs), dst, done["agg_med"], floor, th("RATIO_INCAST") * 100, base_name, base, done["fair"])
    if done["agg_med"] < floor:
        return fail(detail)
    return ok(detail)


def case_incast7(ctx, dst_index):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    dst_group = groups[dst_index]
    other = groups[1 - dst_index]
    dst = dst_group[0]
    srcs = [g for g in dst_group if g != dst] + list(other)
    key = "swa_write" if dst_index == 0 else "swb_write"
    side = sw_name(dst_index)
    base = ctx.state.get(key)
    if base is None:
        return fail("缺少同 %s 写基线" % side)
    sec = ctx.args.stress if ctx.args.stress else 20
    ctx.hop = "七打一→%s" % side
    note(ctx, "开始 七打一  GPU %s -> GPU%d（同 %s 三张加对侧四张）" % (gpu_csv(srcs), dst, side))
    done, err = run_pattern(
        ctx,
        ["--mode", "incast", "--src", gpu_csv(srcs), "--dst", str(dst),
         "--seconds", str(sec), "--sample", "5"],
        sec + 180,
        False,
        True,
    )
    if err:
        return err
    floor = th("RATIO_INCAST") * base
    detail = "七打一 -> %s GPU%d 聚合 %.2f GB/s，门禁 %.2f（%.0f%% x 同 %s 写中位 %.2f），公平性 %.2f" % (
        side, dst, done["agg_med"], floor, th("RATIO_INCAST") * 100, side, base, done["fair"])
    if done["agg_med"] < floor:
        return fail(detail)
    return ok(detail)


def case_fabric_single(ctx, direction):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    src, dst = groups[0][0], groups[1][0]
    way = "写" if direction == "write" else "读"
    ctx.hop = "跨 SW-0→SW-1"
    note(ctx, "开始 跨 SW-0→SW-1 %s  GPU%d->GPU%d" % (way, src, dst))
    done, err = run_pattern(
        ctx,
        ["--mode", "pairs", "--map", "%d:%d" % (src, dst), "--dir", direction,
         "--seconds", "10", "--sample", "5"],
        180,
        False,
        False,
    )
    if err:
        return err
    if direction == "write":
        base = base_min(ctx, "swa_write", "swb_write")
        ctx.state["fabric_write"] = done["agg_med"]
        base_name = "SW-0 与 SW-1 写基线的较小值"
    else:
        base = base_min(ctx, "swa_read", "swb_read")
        ctx.state["fabric_read"] = done["agg_med"]
        base_name = "SW-0 与 SW-1 读基线的较小值"
    if base is None:
        return fail("缺少同 Switch 基线")
    if not has_fabric(topo):
        why = "指定无 fabric" if FABRIC.mode is False else "跨域 %s" % (topo.cross or "未知")
        detail = "无 fabric（%s），跨 SW-0→SW-1  GPU%d->GPU%d %s %.2f GB/s，同 Switch 基线 %.2f，不按 %.0f%% 考核" % (
            why, src, dst, way, done["agg_med"], base, th("RATIO_FABRIC_SINGLE") * 100)
        return ok(detail)
    floor = th("RATIO_FABRIC_SINGLE") * base
    detail = "跨 SW-0→SW-1  GPU%d->GPU%d %s %.2f GB/s，门禁 %.2f（%.0f%% x %s %.2f）" % (
        src, dst, way, done["agg_med"], floor, th("RATIO_FABRIC_SINGLE") * 100, base_name, base)
    if done["agg_med"] < floor:
        return fail(detail)
    return ok(detail)


def case_fabric_uni(ctx):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    single = ctx.state.get("fabric_write")
    if single is None:
        return fail("缺少 Fabric 单流写")
    pairs = list(zip(groups[0], groups[1]))
    sec = ctx.args.stress if ctx.args.stress else 20
    ctx.hop = "跨 SW-0→SW-1"
    note(ctx, "开始 跨 SW-0→SW-1 四对同向  %s" % " ".join("GPU%d->GPU%d" % pair for pair in pairs))
    done, err = run_pattern(
        ctx,
        ["--mode", "pairs", "--map", map_str(pairs), "--dir", "write",
         "--seconds", str(sec), "--sample", "5"],
        sec + 180,
        True,
        True,
    )
    if err:
        return err
    links = th("FABRIC_LINKS")
    floor = th("RATIO_BISECTION") * single * links
    ctx.state["fabric_uni"] = done["agg_med"]
    detail = "跨 SW-0→SW-1 四对同向聚合 %.2f GB/s，门禁 %.2f（%.2f x 单流 %.2f x %d 条）。每条流约 %.2f GB/s" % (
        done["agg_med"], floor, th("RATIO_BISECTION"), single, links, done["agg_med"] / max(1, len(pairs)))
    if done["agg_med"] < floor:
        return fail(detail)
    return ok(detail)


def case_fabric_bidi(ctx):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    uni = ctx.state.get("fabric_uni")
    if uni is None:
        return fail("缺少四对单向聚合")
    pairs = list(zip(groups[0], groups[1]))
    sec = ctx.args.stress if ctx.args.stress else 20
    ctx.hop = "跨 SW-0↔SW-1"
    note(ctx, "开始 跨 SW-0↔SW-1 四对双向  %s" % " ".join("GPU%d↔GPU%d" % pair for pair in pairs))
    done, err = run_pattern(
        ctx,
        ["--mode", "bidi", "--map", map_str(pairs), "--dir", "write",
         "--seconds", str(sec), "--sample", "5"],
        sec + 180,
        True,
        True,
    )
    if err:
        return err
    floor = th("RATIO_BIDI") * uni
    detail = "跨 SW-0↔SW-1 四对双向聚合 %.2f GB/s，门禁 %.2f（%.2f x 单向 %.2f）" % (
        done["agg_med"], floor, th("RATIO_BIDI"), uni)
    if done["agg_med"] < floor:
        return fail(detail)
    return ok(detail)


def case_alltoall8(ctx):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    exe = nccl_exe(ctx, ["alltoall_perf", "all_to_all_perf"])
    if not exe:
        return fail("未找到 alltoall_perf，设置 NCCL_HOME")
    gpus = groups[0] + groups[1]
    dump = os.path.join(ctx.logdir, "nccl_topo.xml")
    ctx.hop = "跨 SW-0/SW-1"
    note(ctx, "开始 八卡 Alltoall，含跨 SW-0 与 SW-1  GPU %s" % gpu_csv(gpus))
    rec, msg = nccl_once(ctx, exe, gpus, "8M", "256M", 10, 900, {"NCCL_TOPO_DUMP_FILE": dump})
    ctx.hop = ""
    if rec is None:
        return fail(msg)
    ctx.state["alltoall8"] = rec["busbw"]
    if rec["busbw"] <= 0:
        return fail("busbw %.2f" % rec["busbw"])
    return ok("跨 SW-0/SW-1 八卡 Alltoall busbw %.2f GB/s（%d 字节），拓扑文件 %s" % (rec["busbw"], rec["size"], dump))


def case_alltoall_stress(ctx):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    exe = nccl_exe(ctx, ["alltoall_perf", "all_to_all_perf"])
    if not exe:
        return fail("未找到 alltoall_perf，设置 NCCL_HOME")
    if ctx.args.soak:
        sec = ctx.args.soak
    elif ctx.args.stress:
        sec = ctx.args.stress
    else:
        sec = 60
    gpus = groups[0] + groups[1]
    ctx.hop = "跨 SW-0/SW-1"
    note(ctx, "开始 八卡 Alltoall 持续，含跨 SW-0 与 SW-1  GPU %s" % gpu_csv(gpus))
    samples, msg = stress_nccl(ctx, exe, gpus, "64M", sec)
    ctx.hop = ""
    if samples is None:
        return fail(msg)
    lo, mid = min(samples), median(samples)
    detail = "跨 SW-0/SW-1 %d 秒，%d 个采样，最低 %.2f，中位 %.2f GB/s" % (sec, len(samples), lo, mid)
    if mid <= 0 or lo < th("RATIO_STRESS_MIN") * mid:
        return fail(detail)
    return ok(detail)


def case_p2p_off(ctx):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    exe = nccl_exe(ctx, ["alltoall_perf", "all_to_all_perf"])
    if not exe:
        return fail("未找到 alltoall_perf，设置 NCCL_HOME")
    gpus = groups[0] + groups[1]
    on, msg = nccl_once(ctx, exe, gpus, "64M", "64M", 8, 300)
    if on is None:
        return fail("打开 P2P：" + msg)
    code, out = run_nccl(ctx, exe, gpus, "64M", "64M", 8, 300, {"NCCL_P2P_DISABLE": "1"})
    if code == 124:
        return ok("打开 P2P busbw %.2f GB/s；关闭 P2P 后超时，P2P 路径在干活" % on["busbw"])
    if code != 0:
        return fail("关闭 P2P 退出码 %s" % code)
    rec = parse_nccl(out)
    if rec is None:
        return fail("关闭 P2P 后没有 busbw")
    floor = th("RATIO_P2P") * rec["busbw"]
    detail = "打开 %.2f GB/s，关闭 %.2f GB/s，门禁打开 >= %.2f" % (on["busbw"], rec["busbw"], floor)
    if not has_fabric(topo):
        return ok(detail + "。没有 fabric，关闭 P2P 可以更高，不按这个比例判失败")
    if on["busbw"] < floor:
        return fail(detail + "。流量没有走 P2P")
    return ok(detail)


def case_aer(ctx):
    after = parse_uesta(pci_blob())
    before = ctx.pci_before or {}
    comparable = {bdf: {k: v for k, v in bits.items() if k in before.get(bdf, {})}
                  for bdf, bits in after.items()}
    fatal = new_fatal(before, comparable)
    correctable = new_correctable(before, comparable)
    dmesg_after = dmesg_text()
    xid_after = dmesg_hits(dmesg_after, XID_RE) if dmesg_after is not None else None
    assert_after = dmesg_hits(dmesg_after, ASSERT_RE) if dmesg_after is not None else None
    notes = []
    failed = False
    fields = UE_FATAL | CE_BITS
    endpoints = {bdf for snapshot in (ctx.pci_before or {}, after)
                 for bdf, bits in snapshot.items() if fields.intersection(bits)}
    gaps = []
    for bdf in sorted(endpoints):
        start = fields.intersection((ctx.pci_before or {}).get(bdf, {}))
        end = fields.intersection(after.get(bdf, {}))
        if start != end or not (start & UE_FATAL and start & CE_BITS):
            gaps.append(bdf)
    if not endpoints or gaps:
        failed = True
        notes.append("AER 证据不完整，无法判定：%s" % (", ".join(gaps) or "无可比较的 UESta/CESta"))
    if fatal:
        failed = True
        notes.append("新的不可纠正错误 " + show_bits(fatal))
    elif endpoints and not gaps:
        notes.append("UESta 没有新增致命位")
    if correctable:
        failed = True
        notes.append("新的可纠正错误 " + show_bits(correctable))
    elif endpoints and not gaps:
        notes.append("CESta 没有新增可纠正位")
    if ctx.xid_before is None or xid_after is None:
        failed = True
        notes.append("dmesg 证据不完整，无法判定 Xid")
    else:
        fresh = sorted(xid_after - ctx.xid_before)
        if fresh:
            failed = True
            notes.append("新的 Xid " + " | ".join(fresh[:4]))
        else:
            notes.append("没有新的 Xid")
    if ctx.assert_before is None or assert_after is None:
        failed = True
        notes.append("dmesg 证据不完整，无法判定 NVRM assert")
    else:
        fresh_assert = sorted(assert_after - ctx.assert_before)
        if fresh_assert:
            failed = True
            notes.append("新的 NVRM assert %d 种：%s" % (len(fresh_assert), " | ".join(fresh_assert[:2])))
        else:
            notes.append("没有新的 NVRM assert")
    detail = "；".join(notes)
    if failed:
        return fail(detail)
    return ok(detail)


def case_allreduce8(ctx):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    exe = nccl_exe(ctx, ["all_reduce_perf"])
    if not exe:
        return fail("未找到 all_reduce_perf，设置 NCCL_HOME")
    gpus = groups[0] + groups[1]
    ctx.hop = "跨 SW-0/SW-1"
    note(ctx, "开始 八卡 Allreduce，含跨 SW-0 与 SW-1  GPU %s" % gpu_csv(gpus))
    rec, msg = nccl_once(ctx, exe, gpus, "8M", "256M", 10, 900)
    ctx.hop = ""
    if rec is None:
        return fail(msg)
    if rec["busbw"] <= 0:
        return fail("busbw %.2f" % rec["busbw"])
    return ok("跨 SW-0/SW-1 八卡 Allreduce busbw %.2f GB/s（%d 字节）。这是数据并行数字，不与拷贝引擎基线比较" % (rec["busbw"], rec["size"]))


def case_allreduce_sw(ctx):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    exe = nccl_exe(ctx, ["all_reduce_perf"])
    if not exe:
        return fail("未找到 all_reduce_perf，设置 NCCL_HOME")
    vals = []
    for index, group in enumerate(groups):
        side = sw_name(index)
        ctx.hop = "同 %s" % side
        note(ctx, "开始 同 %s Allreduce  GPU %s" % (side, gpu_csv(group)))
        rec, msg = nccl_once(ctx, exe, group, "8M", "256M", 10, 600)
        ctx.hop = ""
        if rec is None:
            return fail(msg)
        vals.append(rec["busbw"])
    gap = spread(vals[0], vals[1])
    detail = "SW-0 %.2f GB/s，SW-1 %.2f GB/s，相差 %.1f%%" % (vals[0], vals[1], gap * 100)
    if min(vals) <= 0 or gap > th("RATIO_SYMMETRY"):
        return fail(detail)
    return ok(detail)


def case_pp(ctx):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    exe = nccl_exe(ctx, ["sendrecv_perf"])
    if not exe:
        return fail("未找到 sendrecv_perf，设置 NCCL_HOME")
    pairs = list(zip(groups[0], groups[1]))
    note(ctx, "开始 跨 SW-0→SW-1 四对 Send/Recv  %s" % " ".join("GPU%d->GPU%d" % pair for pair in pairs))
    procs = []
    logs = []
    for idx, (a, b) in enumerate(pairs):
        path = os.path.join(ctx.logdir, "pp.pair%d.log" % idx)
        fh = open(path, "w", encoding="utf-8", newline="\n")
        env = child_env({"CUDA_VISIBLE_DEVICES": "%d,%d" % (a, b), "NCCL_P2P_LEVEL": "SYS"})
        cmd = [exe, "-b", "64M", "-e", "64M", "-g", "2", "-n", "10", "-c", "1"]
        fh.write("$ " + " ".join(cmd) + "\n")
        fh.flush()
        proc = subprocess.Popen(cmd, stdout=fh, stderr=subprocess.STDOUT, env=env)
        procs.append(proc)
        logs.append((fh, path, a, b))
    bus = []
    failed = ""
    for proc, (fh, path, a, b) in zip(procs, logs):
        try:
            proc.wait(timeout=240)
        except subprocess.TimeoutExpired:
            _kill_timed_out(proc)
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
            failed = "GPU%d 与 GPU%d Send/Recv 超时" % (a, b)
        fh.close()
        text = open(path, encoding="utf-8", errors="replace").read()
        ctx.write("--- GPU%d GPU%d ---\n%s" % (a, b, text))
        rec = parse_nccl(text)
        if failed:
            continue
        if proc.returncode != 0 or rec is None:
            failed = "GPU%d 与 GPU%d Send/Recv 失败" % (a, b)
            continue
        bus.append(rec["busbw"])
    for proc, _item in zip(procs, logs):
        if proc.poll() is None:
            _kill_timed_out(proc)
    if failed or not bus:
        return fail(failed or "没有 Send/Recv 结果")
    gap = min(bus) / max(bus) if max(bus) > 0 else 0
    detail = "四对 busbw %s，最低/最高 %.2f" % (", ".join("%.2f" % v for v in bus), gap)
    if gap < th("RATIO_FAIR"):
        return fail(detail)
    return ok(detail)


def case_mix(ctx):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    err = need_pattern(ctx)
    if err:
        return err
    exe = nccl_exe(ctx, ["alltoall_perf", "all_to_all_perf"])
    if not exe:
        return fail("未找到 alltoall_perf，设置 NCCL_HOME")
    gpus = groups[0] + groups[1]
    note(ctx, "开始 跨 SW-0/SW-1 八卡 Alltoall，同时八卡 H2D  GPU %s" % gpu_csv(gpus))
    solo, msg = nccl_once(ctx, exe, gpus, "64M", "64M", 5, 300)
    if solo is None:
        return fail("单独 Alltoall：" + msg)
    sec = 40
    argv = [ctx.pattern, "--mode", "h2d", "--gpus", gpu_csv(gpus),
            "--seconds", str(sec), "--sample", "5", "--bytes", "67108864"]
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            universal_newlines=True, env=child_env())
    time.sleep(2)
    mixed, msg = nccl_once(ctx, exe, gpus, "64M", "64M", 5, 300)
    try:
        proc.wait(timeout=sec + 30)
    except subprocess.TimeoutExpired:
        _kill_timed_out(proc)
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
    out, _ = "", ""
    if proc.stdout:
        out = proc.stdout.read()
    ctx.write(out or "")
    if proc.returncode not in (0, None):
        return fail("H2D 退出码 %s" % proc.returncode)
    if mixed is None:
        return fail("混合时 Alltoall：" + msg)
    floor = th("RATIO_MIX") * solo["busbw"]
    detail = "单独 %.2f GB/s，混合 %.2f GB/s，门禁 %.2f" % (solo["busbw"], mixed["busbw"], floor)
    if mixed["busbw"] < floor:
        return fail(detail)
    return ok(detail)


def case_small_allreduce(ctx):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    exe = nccl_exe(ctx, ["all_reduce_perf"])
    if not exe:
        return fail("未找到 all_reduce_perf，设置 NCCL_HOME")
    gpus = groups[0] + groups[1]
    ctx.hop = "跨 SW-0/SW-1"
    note(ctx, "开始 八卡小包 Allreduce，含跨 SW-0 与 SW-1  GPU %s" % gpu_csv(gpus))
    rec, msg = nccl_once(ctx, exe, gpus, "256", "8K", 50, 300)
    ctx.hop = ""
    if rec is None:
        return fail(msg)
    return ok("最大档 %d 字节 time %.2f us，busbw %.3f GB/s。不设带宽下限" % (rec["size"], rec["time"], rec["busbw"]))


def case_latency(ctx):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    exe = nccl_exe(ctx, ["sendrecv_perf"])
    if not exe:
        return fail("未找到 sendrecv_perf，设置 NCCL_HOME")
    ctx.hop = "同 SW-0"
    note(ctx, "开始 同 SW-0 延迟  GPU%d->GPU%d" % (groups[0][0], groups[0][1]))
    same, msg = nccl_once(ctx, exe, groups[0][:2], "256", "256", 200, 180)
    ctx.hop = ""
    if same is None:
        return fail("同 SW-0：" + msg)
    ctx.hop = "跨 SW-0→SW-1"
    note(ctx, "开始 跨 SW-0→SW-1 延迟  GPU%d->GPU%d" % (groups[0][0], groups[1][0]))
    cross, msg = nccl_once(ctx, exe, [groups[0][0], groups[1][0]], "256", "256", 200, 180)
    ctx.hop = ""
    if cross is None:
        return fail("跨 SW-0→SW-1：" + msg)
    limit = th("RATIO_LATENCY") * same["time"]
    detail = "同 SW-0 %.2f us，跨 SW-0→SW-1 %.2f us，门禁 %.2f us" % (same["time"], cross["time"], limit)
    if same["time"] <= 0 or cross["time"] > limit:
        return fail(detail)
    return ok(detail)


def case_tp8(ctx):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    exe = nccl_exe(ctx, ["all_reduce_perf"])
    if not exe:
        return fail("未找到 all_reduce_perf，设置 NCCL_HOME")
    gpus = groups[0] + groups[1]
    ctx.hop = "跨 SW-0/SW-1"
    note(ctx, "开始 八卡小包 Allreduce 反例，含跨 SW-0 与 SW-1  GPU %s" % gpu_csv(gpus))
    rec, msg = nccl_once(ctx, exe, gpus, "256", "1M", 20, 300)
    ctx.hop = ""
    if rec is None:
        return fail(msg)
    return ok("反例跑完。最大档 %d 字节 time %.2f us，busbw %.3f GB/s。不设带宽门禁" % (rec["size"], rec["time"], rec["busbw"]))


def case_host(ctx, mode):
    topo = load_topo(ctx)
    groups, err = _groups_or_err(ctx, topo)
    if err:
        return err
    err = need_pattern(ctx)
    if err:
        return err
    gpus = groups[0] + groups[1]
    sec = ctx.args.stress if ctx.args.stress else 20
    link_err, rows, _out = load_and_sample_links(ctx, mode, gpus, sec)
    if link_err:
        return link_err
    bad, missing = bad_links(rows, set(gpus))
    if missing or bad:
        return fail("链路 %s %s" % (missing, ", ".join(bad)))
    done = parse_done(_out)
    extra = ""
    if done:
        extra = "，聚合 %.2f GB/s，公平性 %.2f" % (done["agg_med"], done["fair"])
    return ok("%s 跑完，加压期间链路保持最大宽度%s" % (mode.upper(), extra))


def pci_blob():
    if not shutil.which("lspci"):
        return ""
    try:
        proc = subprocess.run(["lspci", "-D", "-vv"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              universal_newlines=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    text = proc.stdout or ""
    if proc.returncode == 0 or "UESta" in text or "CESta" in text:
        return text
    return ""


def dmesg_text():
    last = None
    for cmd in (["dmesg", "-T"], ["dmesg"]):
        try:
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  universal_newlines=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            last = None
            continue
        if proc.returncode == 0:
            return proc.stdout or ""
        last = None
    return last


def join_results(results, ctx):
    for item in results:
        line = "[%s] %s" % (item.status, item.detail)
        if item.status == "FAIL":
            ctx.error(line)
        else:
            ctx.info(line)
    text = "；".join(item.detail for item in results if item.detail)
    if any(item.status == "FAIL" for item in results):
        result = fail(text)
    elif results and all(item.status == "SKIP" for item in results):
        result = skip(text)
    else:
        result = ok(text)
    result.shown = True
    return result


def case_env(ctx):
    return join_results([case_topo(ctx), case_p2p(ctx)], ctx)


def case_matrices(ctx):
    parts = [
        case_matrix(ctx, 0, "write", "swa_write"),
        case_matrix(ctx, 0, "read", "swa_read"),
        case_matrix(ctx, 1, "write", "swb_write"),
        case_matrix(ctx, 1, "read", "swb_read"),
    ]
    if ctx.state.get("swa_write") is not None and ctx.state.get("swb_write") is not None:
        parts.append(case_symmetry(ctx))
    return join_results(parts, ctx)


def case_alltoall_both(ctx):
    return join_results([case_alltoall_sw(ctx, 0), case_alltoall_sw(ctx, 1)], ctx)


def case_incast_both(ctx):
    return join_results([case_incast(ctx, 0, False), case_incast(ctx, 1, False)], ctx)


def case_incast7_both(ctx):
    return join_results([case_incast7(ctx, 0), case_incast7(ctx, 1)], ctx)


def case_fabric_rw(ctx):
    return join_results([
        case_fabric_single(ctx, "write"),
        case_fabric_single(ctx, "read"),
    ], ctx)


def case_fabric_load(ctx):
    uni = case_fabric_uni(ctx)
    if uni.status != "PASS":
        return uni
    return join_results([uni, case_fabric_bidi(ctx)], ctx)


def case_alltoall_full(ctx):
    scan = case_alltoall8(ctx)
    if scan.status != "PASS":
        return scan
    return join_results([scan, case_alltoall_stress(ctx)], ctx)


def case_allreduce(ctx):
    return join_results([case_allreduce8(ctx), case_allreduce_sw(ctx)], ctx)


def case_small(ctx):
    return join_results([case_small_allreduce(ctx), case_latency(ctx)], ctx)


def case_uplink(ctx):
    return join_results([case_host(ctx, "h2d"), case_host(ctx, "d2h")], ctx)


class Case(object):
    def __init__(self, cid, pri, title, purpose, traffic, rule, fn, stress=False, soak=False):
        self.id = cid
        self.pri = pri
        self.title = title
        self.purpose = purpose
        self.traffic = traffic
        self.rule = rule
        self.fn = fn
        self.stress = stress
        self.soak = soak


def build_cases():
    return [
        Case("TC-P0-01", "P0", "拓扑、链路与 P2P",
             "确认 4+4 分组、加压后链路回到最大宽度，并且同域和跨域都能 P2P",
             "八卡同时 H2D；再读 P2P 读写能力位",
             "分组为 4+4 或与 SW_0/SW_1 一致；每张卡 Current Gen 和 Width 等于 Max；同组与跨组 r/w 都是 OK",
             case_env),
        Case("TC-P0-02", "P0", "同 Switch 读写矩阵",
             "两颗芯片各自建立读写基线，并比较是否对称",
             "每颗 Switch 内串行一对一 CE 写和读",
             "每颗最慢一对不低于最快一对的 RATIO_PORT；两颗写中位相差不超过 RATIO_SYMMETRY。读方向相差只记录。读方向 nvbandwidth 与 pcie_pattern 相差不超过 25%；写方向会降频，对拍只记录",
             case_matrices),
        Case("TC-P0-03", "P0", "同 Switch 四卡 Alltoall",
             "两颗 Switch 各自满交叉，对应 MoE 落在一颗 Switch 里",
             "两颗 Switch 各自 NCCL Alltoall，4 卡同时",
             "两边都成功且 busbw 大于 0，相差不超过 RATIO_SYMMETRY",
             case_alltoall_both),
        Case("TC-P0-04", "P0", "同 Switch 三打一",
             "打两颗芯片各自单个出口的缓冲和 credit",
             "每颗 Switch 内随机抽一张做目的卡，其余三张同时写它",
             "两边聚合都不低于 RATIO_INCAST x 该 Switch 写中位；公平性和采样抖动同时达标",
             case_incast_both, stress=True),
        Case("TC-P0-05", "P0", "Fabric 单流读写",
             "一条跨 Switch 的写和读，应当接近同 Switch 单流",
             "SW-0 第一张卡与 SW-1 第一张卡，先写再读",
             "有 fabric（跨域 PXB，或 diagnostics cs set 配了通道）时，写不低于 RATIO_FABRIC_SINGLE x 两颗写基线的较小值，读用读基线。没有 fabric（跨域不是 PXB，或 --no-fabric）时只记录带宽，不按这个比例判失败",
             case_fabric_rw),
        Case("TC-P0-06", "P0", "Fabric 四对单向与双向",
             "四张卡同时挤过 fabric，并看全双工",
             "0-4、1-5、2-6、3-7 先同时写，再同时双向写",
             "单向聚合不低于 RATIO_BISECTION x 单流写 x FABRIC_LINKS；双向聚合不低于 RATIO_BIDI x 单向聚合",
             case_fabric_load, stress=True),
        Case("TC-P0-07", "P0", "跨 Switch 四打一",
             "对侧四张卡同时写一张卡，打 fabric 出口热点",
             "SW-0 四卡同时写 SW-1 第一张卡",
             "聚合不低于 RATIO_INCAST x Fabric 单流写；公平性和采样抖动同时达标",
             lambda ctx: case_incast(ctx, 0, True), stress=True),
        Case("TC-P0-11", "P0", "七打一",
             "同侧三张卡和对侧四张卡同时写一张卡，压这颗 Switch 的出口",
             "其余七张卡写 SW-0 第一张卡，再写 SW-1 第一张卡",
             "聚合不低于 RATIO_INCAST x 目标所在 Switch 的写中位。本地流和对侧流速率不同，不卡公平性",
             case_incast7_both, stress=True),
        Case("TC-P0-08", "P0", "八卡 Alltoall",
             "MoE 全卡通信，先扫描再固定大块压测",
             "8 卡 Alltoall，先 8MB 到 256MB，再 64MB 持续",
             "扫描 busbw 大于 0；压测采样最低不低于中位的 RATIO_STRESS_MIN。压测默认 60 秒，--stress 或 --soak 加长",
             case_alltoall_full, stress=True, soak=True),
        Case("TC-P0-09", "P0", "关闭 P2P 对照",
             "确认八卡 Alltoall 走的是 P2P，而不是主机内存来回搬",
             "64MB Alltoall，先以 NCCL_P2P_LEVEL=SYS 打开 P2P，再关闭",
             "有 fabric 时，打开的 busbw 不低于 RATIO_P2P x 关闭时的 busbw。没有 fabric 时两次都跑完即过，不比高低",
             case_p2p_off),
        Case("TC-P0-10", "P0", "结束 AER 与 Xid",
             "整轮压测没有留下不可纠正错误、可纠正错误或驱动 assert",
             "比较开跑前和结束时的 UESta、CESta、dmesg Xid 和 NVRM assert",
             "致命 UESta 和 CESta 都没有新的加号；dmesg 没有新的 Xid，也没有新的 NVRM assert",
             case_aer),
        Case("TC-P1-01", "P1", "Allreduce",
             "客户数据并行，以及 TP=4 锁在一颗 Switch 里的层间集合通信",
             "先 8 卡 Allreduce，再两颗 Switch 各自 4 卡 Allreduce，8MB 到 256MB",
             "都成功且 busbw 大于 0。八卡不与 CE 基线比较；两颗 4 卡相差不超过 RATIO_SYMMETRY",
             case_allreduce),
        Case("TC-P1-02", "P1", "PP 四对 Send/Recv",
             "两阶段流水：每张卡把激活送给对侧对应卡",
             "四对独立 sendrecv，同时跑",
             "四对都成功，busbw 最低不低于最高的 RATIO_FAIR",
             case_pp),
        Case("TC-P1-03", "P1", "Alltoall 同时 H2D",
             "训练一步里通信和数据加载叠在一起",
             "八卡 H2D 进行时再跑 64MB Alltoall",
             "混合 busbw 不低于 RATIO_MIX x 同大小单独 Alltoall",
             case_mix),
        Case("TC-P1-04", "P1", "小包集合通信与跨域延迟",
             "Decode 短消息，以及跨 fabric 多一跳的延迟",
             "8 卡 Allreduce，256B 到 8KB；再 256B Send/Recv，同 Switch 一对和跨 Switch 一对",
             "小包 Allreduce 跑完即可。跨 Switch time 不高于 RATIO_LATENCY x 同 Switch time",
             case_small),
        Case("TC-P2-01", "P2", "TP=8 小包反例",
             "每层都跨 fabric 的切法，只用来说明代价",
             "8 卡 Allreduce，256B 到 1MB",
             "跑完即通过，不设带宽门禁",
             case_tp8),
        Case("TC-P2-02", "P2", "八卡并发 H2D 与 D2H",
             "数据加载和 Checkpoint 打上联，不打 fabric",
             "八卡同时 Host 到 Device，再 Device 到 Host",
             "两个方向都跑完，加压期间链路保持 Max",
             case_uplink, stress=True),
    ]


CASES = build_cases()


def format_case_list():
    """用例表文本。``--list`` 与 sanitytest ``switch_stress_main --list`` 共用。"""
    lines = [
        "默认 P0 跑 Switch 压测。TC-P0-03、TC-P0-09 以及 P1/P2 要用 --priority all 或 --case",
        "%-10s %-3s %-4s %s" % ("编号", "级", "默认", "用例"),
    ]
    focus = set(P0_STRESS)
    for case in CASES:
        mark = ""
        if case.stress:
            mark += "  --stress"
        if case.soak:
            mark += "  --soak"
        flag = "是" if case.id in focus else "否"
        lines.append("%-10s %-3s %-4s %s%s" % (case.id, case.pri, flag, case.title, mark))
    return lines


def render_md():
    lines = []
    lines.append("# 双 Switch 八卡压测用例")
    lines.append("")
    lines.append("适用拓扑：两颗 PCIe Switch，各接 4 张 GPU，两颗之间用 fabric 互联。脚本按没有 NVLink 的 GPU 来判。GPU 下标与 `nvidia-smi` 一致，进程里会设置 `CUDA_DEVICE_ORDER=PCI_BUS_ID`。")
    lines.append("")
    lines.append("## 优先级")
    lines.append("")
    lines.append("| 优先级 | 做什么 | 什么时候必须过 |")
    lines.append("| --- | --- | --- |")
    lines.append("| P0 | 证明两颗芯片内部交叉、fabric、P2P 路径和 AER | 板卡或交换固件发布前 |")
    lines.append("| P1 | 客户会跑的集合通信和训练一步的叠法 | 给客户出数、签收整机 |")
    lines.append("| P2 | 上联，以及不推荐的 TP=8 切法 | 需要时补测。TP=8 跑完即过，不设带宽门禁 |")
    lines.append("")
    lines.append("默认 `--priority P0` 跑 Switch 压测：`TC-P0-01` 开跑条件，`TC-P0-02` 和 `TC-P0-05` 做本次相对基线，然后三打一、fabric 四对、四打一、七打一和八卡 Alltoall，结束时跑 `TC-P0-10`。`TC-P0-03` 同 Switch Alltoall、`TC-P0-09` 关闭 P2P 对照，以及 P1、P2，要用 `--priority all` 或 `--case`。只点一个编号时依赖项仍会补上；`--no-deps` 则只跑点名的那条。同一条用例里的检查一起通过才算通过。")
    lines.append("")
    lines.append("D2D memory write 过程中 GPU 会降频，竞品 Switch 上也有同样现象。本包用同一次运行的相对基线，不把写带宽拿去对线速。写方向的 nvbandwidth 对拍只记录。")
    lines.append("")
    lines.append("## 通过线")
    lines.append("")
    lines.append("带宽门禁都是这一次运行内部的相对值。同 Switch 串行大块写的中位数当作 1.0x，不跟 PCIe 线速理论值比较。")
    lines.append("")
    lines.append("| 变量 | 默认 | 含义 |")
    lines.append("| --- | --- | --- |")
    for key in [
        "RATIO_PORT", "RATIO_SYMMETRY", "RATIO_FABRIC_SINGLE", "RATIO_BISECTION",
        "RATIO_BIDI", "RATIO_INCAST", "RATIO_FAIR", "RATIO_STRESS_MIN",
        "RATIO_P2P", "RATIO_MIX", "RATIO_LATENCY", "FABRIC_LINKS",
    ]:
        lines.append("| `%s` | %s | 可用同名环境变量覆盖 |" % (key, THRESHOLDS[key]))
    lines.append("")
    lines.append("`FABRIC_LINKS` 是两颗 Switch 之间同时能走的 fabric 条数。默认 1，也就是四对同向一起跑时，聚合接近一条单流，每条流大约变成四分之一。这是过订阅。聚合低于 `0.85 x 单流 x 条数` 才算 fabric 没喂饱。条数数完再导出变量，少设一条会把单链路故障放过去。")
    lines.append("")
    lines.append("没写下面的参数时，按 `nvidia-smi` 的跨域标记自动判断，只有 `PXB` 才按有 fabric 考核。要在开跑前用 diagnostics 配 fabric，用 `--crosslink`。值可以是 crosslink.json、引号里的 6 个整数，或 `auto`（`cs get` 自动选两片各一口）。通道条数取配置里完整的 usp/dsp 对数；6 个数字 / auto 算 1 条。`--fabric-links` 可以改这个条数。`--no-fabric` 表示这台机器没有 fabric，不调用 diagnostics，`TC-P0-05` 不按同 Switch 比例判失败。")
    lines.append("")
    lines.append("```bash")
    lines.append("./run_suite.sh --priority P0 --crosslink crosslink.json")
    lines.append("./run_suite.sh --priority P0 --crosslink \"0 0 0 1 4 0\"")
    lines.append("./run_suite.sh --priority P0 --crosslink auto")
    lines.append("./run_suite.sh --priority P0 --no-fabric")
    lines.append("```")
    lines.append("")
    lines.append("对应的 diagnostics 命令是 `diagnostics -i 0 cs set crosslink.json`，或者 `diagnostics -i 0 cs set 0 0 0 1 4 0`。6 个数字依次是 usp switch、usp port、usp clock、dsp switch、dsp port、dsp clock。工具不在 PATH 上时用 `--diag` 指到可执行文件，设备号用 `--diag-index`。")
    lines.append("")
    lines.append("分组识别错了时：")
    lines.append("")
    lines.append("```bash")
    lines.append("export SW_0=0,1,2,3")
    lines.append("export SW_1=4,5,6,7")
    lines.append("```")
    lines.append("")
    lines.append("## 用例")
    lines.append("")
    lines.append("| 编号 | 优先级 | 用例 | 目的 | 流量 | 通过准则 |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for case in CASES:
        lines.append("| %s | %s | %s | %s | %s | %s |" % (
            case.id, case.pri, case.title, case.purpose, case.traffic, case.rule))
    lines.append("")
    lines.append("`--stress 秒数` 加长三打一、四对单向与双向、跨 Switch 四打一、七打一、八卡 Alltoall 的压测段，以及 P2 的并发 H2D/D2H。读写矩阵和单流保持短测。")
    lines.append("")
    lines.append("`--soak 秒数` 只加长 `TC-P0-08` 里的 64MB 压测段。发布前用 43200（12 小时）或 86400（24 小时）。")
    lines.append("")
    lines.append("## 执行")
    lines.append("")
    lines.append("把本目录拷到待测机，例如 `/autotest/switch_stress`，在待测机上直接跑。待测机需要 nvidia-smi 和 nvcc。NCCL / nvbandwidth 会自动搜索常见路径（含 `/home/*/nccl-tests*/build`、`/opt/...`），与 `gpu_perf` / `tool_resolve` 口径一致；别处安装时再设 `NCCL_HOME`、`NVBANDWIDTH`。第一次运行会编译 `pcie_pattern`。")
    lines.append("")
    lines.append("NCCL 进程设置 `NCCL_P2P_LEVEL=SYS`，并加 `-c 1` 核对结果。跨域标记是 SYS 时，默认档往往只允许同 Switch 的 P2P，跨 SW-0 与 SW-1 会改走主机内存，busbw 偏低。SYS 允许跨 CPU 的 GPUDirect P2P，集合通信数字会高一档。`TC-P0-09` 的对照仍用 `NCCL_P2P_DISABLE=1` 关掉 P2P。")
    lines.append("")
    lines.append("`pcie_pattern` 在计时结束后把每条流的整段目的缓冲和源数据逐字节比对，不只看开头几 KB。比对失败退出码是 3。")
    lines.append("")
    lines.append("```bash")
    lines.append("cd /autotest/switch_stress")
    lines.append("./run_suite.sh --priority P0")
    lines.append("./run_suite.sh --priority P0 --stress 1800")
    lines.append("./run_suite.sh --priority P0,P1")
    lines.append("./run_suite.sh --case TC-P0-08 --soak 43200")
    lines.append("```")
    lines.append("")
    lines.append("日志在 `logs/时间戳/`。控制台和 `run.log` 同一份，每行带时间戳。每个用例另有一个 log，里面保留命令的完整输出。`summary.tsv` 是汇总，`RESULT.txt` 首行是 PASS 或 FAIL。`TC-P0-02` 读方向再用 nvbandwidth 核对，中位和 pcie_pattern 相差超过 25% 算失败。写方向会降频，对拍只记录。")
    lines.append("")
    lines.append("开跑前按本次选中的用例打印计时段和合计。合计只含写死秒数的段：读写矩阵、Fabric 单流、三打一、四对单向与双向、四打一、七打一、八卡 Alltoall 的 64MB 段，以及选中时的并发 H2D/D2H。NCCL 扫描、拷贝引擎核对、拓扑和 AER 不在合计里。`--stress 1800` 时，每个压测段是 30 分钟，不是整次运行 30 分钟。")
    lines.append("")
    lines.append("## 结果怎么读")
    lines.append("")
    lines.append("- 没有 fabric 时，`TC-P0-05` 只记录跨 Switch 带宽，不要求达到同 Switch 的 `RATIO_FABRIC_SINGLE`。没写参数时，跨域标记不是 `PXB` 即视为没有 fabric。`--no-fabric` 同样按没有 fabric。`--crosslink` 配过通道后按有 fabric，条数给 `TC-P0-06`。测到的单流仍作为 `TC-P0-06`、`TC-P0-07` 的基线。")
    lines.append("- `TC-P0-06` 单向聚合接近 `TC-P0-05` 的单流写，说明 fabric 是一条 x16 被四张卡分。这是预期。")
    lines.append("- `TC-P0-06` 单向聚合明显低于单流，或双向不到单向的 1.6 倍，再查 fabric 的 credit 和仲裁。")
    lines.append("- 有 fabric 时，`TC-P0-09` 打开达不到关闭的 `RATIO_P2P` 倍，说明这轮 Alltoall 没有走 P2P，前面的集合通信不能拿来给 fabric 下结论。没有 fabric 时跨 Switch 本来就进 CPU，关闭 P2P 可以更高，只记录两个数，不判失败。")
    lines.append("- `TC-P1-01` 的八卡 Allreduce 带宽好看，只说明同 Switch 的环大致正常。fabric 看 `TC-P0-06` 和 `TC-P0-08`。")
    lines.append("")
    return "\n".join(lines) + "\n"


def render_csv():
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["编号", "优先级", "用例名称", "目的", "流量", "通过准则", "stress加长", "soak加长"])
    for case in CASES:
        writer.writerow([
            case.id, case.pri, case.title, case.purpose, case.traffic, case.rule,
            "是" if case.stress else "否",
            "是" if case.soak else "否",
        ])
    return buf.getvalue()


def timed_segments(case_ids, args):
    have = set(case_ids)
    stress = args.stress if args.stress else 0

    def paced(default):
        return stress if stress else default

    rows = []
    if "TC-P0-02" in have:
        rows.append(("TC-P0-02", "同 SW 读写矩阵", MATRIX_SEC, 4 * 12))
    if "TC-P0-04" in have:
        rows.append(("TC-P0-04", "同 SW 三打一", paced(20), 2))
    if "TC-P0-05" in have:
        rows.append(("TC-P0-05", "Fabric 单流读写", 10, 2))
    if "TC-P0-06" in have:
        rows.append(("TC-P0-06", "四对单向", paced(20), 1))
        rows.append(("TC-P0-06", "四对双向", paced(20), 1))
    if "TC-P0-07" in have:
        rows.append(("TC-P0-07", "跨 SW 四打一", paced(20), 1))
    if "TC-P0-11" in have:
        rows.append(("TC-P0-11", "七打一", paced(20), 2))
    if "TC-P0-08" in have:
        if args.soak:
            alltoall = args.soak
        elif stress:
            alltoall = stress
        else:
            alltoall = 60
        rows.append(("TC-P0-08", "八卡 Alltoall 64MB", alltoall, 1))
    if "TC-P2-02" in have:
        rows.append(("TC-P2-02", "八卡 H2D", paced(20), 1))
        rows.append(("TC-P2-02", "八卡 D2H", paced(20), 1))
    return rows


def duration_lines(selected, args):
    rows = timed_segments([case.id for case in selected], args)
    lines = ["预计计时:"]
    total = 0
    for case_id, name, each, count in rows:
        sub = each * count
        total += sub
        if count == 1:
            lines.append("  %s %s  %s" % (case_id, name, fmt_span(each)))
        else:
            lines.append("  %s %s  %d 段 x %s = %s" % (case_id, name, count, fmt_span(each), fmt_span(sub)))
    lines.append("计时合计: %s" % fmt_span(total))
    lines.append("未计入 NCCL 扫描、拷贝引擎核对、拓扑和 AER")
    return lines, total


def select_cases(args):
    by_id = {case.id: case for case in CASES}
    order = {case.id: i for i, case in enumerate(CASES)}

    def expand(ids, use_deps):
        chosen = []
        seen = set()

        def add(cid):
            if cid in seen:
                return
            if cid not in by_id:
                raise SystemExit("未知用例 %s" % cid)
            if use_deps:
                for dep in DEPS.get(cid, []):
                    add(dep)
            seen.add(cid)
            chosen.append(cid)

        for cid in ids:
            add(cid)
        chosen.sort(key=lambda item: order[item])
        ordered = [by_id[item] for item in chosen if item != "TC-P0-10"]
        if "TC-P0-10" in chosen:
            ordered.append(by_id["TC-P0-10"])
        return ordered

    if args.case:
        ids = [x.strip() for x in args.case.split(",") if x.strip()]
        return expand(ids, not args.no_deps)
    pris = [x.strip().upper() for x in args.priority.split(",") if x.strip()]
    if "ALL" in pris:
        pris = ["P0", "P1", "P2"]
    # 单独的 P0 是发布压测：基线、fabric/incast 压测和结束 AER。
    # 同 Switch Alltoall、关闭 P2P 对照留给 gpu_perf，需要时再用 all 或 --case。
    if pris == ["P0"]:
        ids = list(P0_STRESS)
    else:
        ids = [case.id for case in CASES if case.pri in pris]
    if "TC-P0-01" not in ids:
        ids.insert(0, "TC-P0-01")
    if "TC-P0-10" not in ids:
        ids.append("TC-P0-10")
    return expand(ids, not args.no_deps)


def topo_fixture(cross):
    lines = []
    conns = []
    for i in range(8):
        row = []
        for j in range(8):
            if i == j:
                row.append("X")
            elif i < 4 and j < 4 or i >= 4 and j >= 4:
                row.append("PIX")
            else:
                row.append(cross)
        conns.append(row)
    for i, row in enumerate(conns):
        numa = 0 if i < 4 else 1
        lines.append("GPU%d %s 0-%d %d" % (i, " ".join(row), 23 + numa, numa))
    return "\n".join(lines)


def self_test():
    topo = parse_topo(topo_fixture("PXB"))
    assert topo is not None
    assert topo.groups == [[0, 1, 2, 3], [4, 5, 6, 7]], topo.groups
    assert topo.cross == "PXB", topo.cross
    assert groups_ok(topo)

    sys_topo = parse_topo(topo_fixture("SYS"))
    assert sys_topo.cross == "SYS"
    assert has_fabric(topo)
    assert not has_fabric(sys_topo)
    saved_mode, saved_links = FABRIC.mode, FABRIC.links
    try:
        apply_fabric(False, None)
        assert not has_fabric(topo)
        apply_fabric(True, None)
        assert has_fabric(sys_topo)
        apply_fabric(None, 2)
        assert th("FABRIC_LINKS") == 2
        new_cfg = {
            "configs": [
                {"usp": {"switch": 0, "port": 8}, "dsp": {"switch": 1, "port": 40}},
                {"usp": {"switch": 0, "port": None}, "dsp": {"switch": 1, "port": 0}},
                {"usp": {"switch": 0, "port": 0}, "dsp": {"switch": 1, "port": 0}},
            ]
        }
        assert crosslink_count(new_cfg) == 2
        old_cfg = {
            "usp_switch_index": 0, "usp_port_index": 0, "usp_clock_index": 0,
            "dsp_switch_index": 1, "dsp_port_index": 4, "dsp_clock_index": 0,
        }
        assert crosslink_count(old_cfg) == 1
        assert diag_set_cmd("diagnostics", 0, "crosslink.json", None) == [
            "diagnostics", "-i", "0", "cs", "set", "crosslink.json"]
        assert diag_set_cmd("diagnostics", 0, "", [0, 0, 0, 1, 4, 0]) == [
            "diagnostics", "-i", "0", "cs", "set", "0", "0", "0", "1", "4", "0"]
        count, path, indexes = parse_crosslink_arg("0 0 0 1 4 0")
        assert count == 1 and path is None and indexes == [0, 0, 0, 1, 4, 0]
        count, path, indexes = parse_crosslink_arg("0,0,0,1,4,0")
        assert count == 1 and indexes == [0, 0, 0, 1, 4, 0]
        # auto 需真实 diag；这里只断言入口接受关键字（失败信息含 auto）
        try:
            parse_crosslink_arg("auto", diag="/nonexistent/diagnostics")
            assert False, "auto without usable cs get should fail"
        except ValueError as ex:
            assert "auto" in str(ex).lower()
    finally:
        apply_fabric(saved_mode, saved_links)

    # 没有 PIX 时按 NUMA 分成两组。
    lines = []
    for i in range(8):
        row = ["X" if i == j else "SYS" for j in range(8)]
        numa = 0 if i < 4 else 1
        lines.append("GPU%d %s 0-23 %d" % (i, " ".join(row), numa))
    numa_topo = parse_topo("\n".join(lines))
    assert numa_topo.groups == [[0, 1, 2, 3], [4, 5, 6, 7]], numa_topo.groups

    p2p_text = "\n".join([
        "GPU0 GPU1",
        "GPU0 X OK",
        "GPU1 OK X",
    ])
    matrix = parse_p2p(p2p_text)
    assert matrix[(0, 1)] == "OK"
    assert matrix[(1, 0)] == "OK"

    done = parse_done("DONE mode=pairs dir=write kind=concurrent samples=4 agg_min=22.5 agg_med=26.0 agg_max=27.0 flow_min=5.5 flow_max=6.6 fair=0.83\n")
    assert done["agg_med"] == 26.0 and done["fair"] == 0.83

    sample = """
memcpy CE GPU(row) <- GPU(column) bandwidth (GB/s)
           0         1
 0       N/A     26.40
 1     22.10       N/A
SUM device_to_device_memcpy_write_ce 48.50
"""
    vals = parse_nvb_matrix(sample)
    assert vals == [26.40, 22.10], vals
    assert abs(median(vals) - 24.25) < 1e-6

    nccl = parse_nccl(
        "#       size         count      type   redop    root     time   algbw   busbw\n"
        "    67108864   16777216     float     sum      -1    1200.0   55.00   96.00\n"
    )
    assert nccl["busbw"] == 96.0 and nccl["size"] == 67108864

    before = parse_uesta(
        "0000:16:00.0 PCI bridge\n"
        "\t\tUESta:\tDLP- SDES- TLP-\n"
        "\t\tCEMsk:\tRxErr+ BadTLP+\n"
        "\t\tCESta:\tRxErr- BadTLP- BadDLLP-\n"
    )
    after = parse_uesta(
        "0000:16:00.0 PCI bridge\n"
        "\t\tUESta:\tDLP- SDES- TLP+\n"
        "\t\tCEMsk:\tRxErr+ BadTLP+\n"
        "\t\tCESta:\tRxErr+ BadTLP- BadDLLP-\n"
    )
    fatal = new_fatal(before, after)
    assert fatal == ["0000:16:00.0 TLP+"], fatal
    assert new_fatal(after, after) == []
    correctable = new_correctable(before, after)
    assert correctable == ["0000:16:00.0 RxErr+"], correctable
    assert new_correctable(after, after) == []
    masked = parse_uesta("0000:16:00.0 PCI bridge\n\t\tCEMsk:\tRxErr+ BadTLP+\n")
    assert "RxErr" not in masked.get("0000:16:00.0", {}), masked
    sample_dmesg = "[Tue Oct 27 13:42:30 2026] NVRM: nvAssertFailedNoLog pIOVAS != NULL\n"
    asserts = dmesg_hits(sample_dmesg, ASSERT_RE)
    assert asserts == {"NVRM: nvAssertFailedNoLog pIOVAS != NULL"}, asserts
    assert dmesg_hits(sample_dmesg, XID_RE) == set()

    ids = [case.id for case in CASES]
    assert len(ids) == len(set(ids))
    assert ids[0] == "TC-P0-01" and ids[-1] == "TC-P2-02"
    assert len(ids) == 17
    class _Pick(object):
        case = ""
        priority = "P0"
        no_deps = False
    picked = [case.id for case in select_cases(_Pick())]
    assert picked[0] == "TC-P0-01" and picked[-1] == "TC-P0-10", picked
    assert "TC-P0-03" not in picked and "TC-P0-09" not in picked, picked
    assert "TC-P0-08" in picked and "TC-P1-01" not in picked, picked
    _Pick.priority = "all"
    all_ids = [case.id for case in select_cases(_Pick())]
    assert "TC-P0-03" in all_ids and "TC-P0-09" in all_ids and "TC-P2-02" in all_ids, all_ids
    for dep, needs in DEPS.items():
        assert dep in ids
        for item in needs:
            assert item in ids
            assert ids.index(item) < ids.index(dep)
    text = render_md()
    for case in CASES:
        assert case.id in text
        assert case.pri in ("P0", "P1", "P2")
    assert "FABRIC_LINKS" in text
    p04 = next(case for case in CASES if case.id == "TC-P0-04")
    assert "随机" in p04.traffic
    rng = random.Random(0)
    seen = set()
    for _ in range(80):
        srcs, dst = pick_same_switch_incast([0, 1, 2, 3], rng)
        assert sorted(srcs + [dst]) == [0, 1, 2, 3]
        assert dst not in srcs
        seen.add(dst)
    assert seen == {0, 1, 2, 3}
    class _Args(object):
        stress = 7200
        soak = 0
    p0_ids = [case.id for case in CASES if case.pri == "P0"]
    _rows, total = duration_lines([case for case in CASES if case.id in p0_ids], _Args())
    expect = MATRIX_SEC * 48 + 7200 * 2 + 20 + 7200 * 2 + 7200 + 7200 * 2 + 7200
    assert total == expect, (total, expect)
    print("self-test ok, %d cases" % len(CASES))
    return 0


def write_exports():
    md_path = os.path.join(ROOT, "测试用例.md")
    csv_path = os.path.join(ROOT, "测试用例.csv")
    with open(md_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(render_md())
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as fh:
        fh.write(render_csv())
    print(md_path)
    print(csv_path)


def capture_start(ctx):
    ctx.pci_before = parse_uesta(pci_blob())
    dmesg_before = dmesg_text()
    ctx.xid_before = dmesg_hits(dmesg_before, XID_RE)
    ctx.assert_before = dmesg_hits(dmesg_before, ASSERT_RE)
    ctx.begin("00_env")
    ctx.write("thresholds %s" % THRESHOLDS)
    ctx.write("fabric=%s" % fabric_label())
    ctx.write("FABRIC_LINKS=%s" % th("FABRIC_LINKS"))
    ctx.write("pattern=%s" % ctx.pattern)
    ctx.write("nccl=%s" % ctx.nccl)
    ctx.write("nvbandwidth=%s" % ctx.nvb)
    ctx.write("NCCL_P2P_LEVEL=SYS")
    topo = load_topo(ctx) if shutil.which("nvidia-smi") else None
    inventory = {
        "nccl_home": ctx.nccl or "",
        "nvbandwidth": ctx.nvb or "",
        "pattern": ctx.pattern or "",
        "groups": [] if topo is None else topo.groups,
        "cross": "" if topo is None else topo.cross,
        "numa": {} if topo is None else topo.numa,
    }
    inv_path = os.path.join(ctx.logdir, "inventory.json")
    with open(inv_path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(inventory, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    ctx.write("inventory=%s" % inv_path)
    execute(ctx, ["uname", "-a"], 15)
    if shutil.which("nvidia-smi"):
        execute(ctx, ["nvidia-smi", "--query-gpu=index,name,driver_version,pci.bus_id", "--format=csv"], 30)
    ctx.end()


def build_parser():
    parser = argparse.ArgumentParser(description="双 Switch fabric 压测")
    parser.add_argument("--priority", default="P0", help="默认 P0 只跑 Switch 压测。P0,P1,P2 或 all 跑该优先级全部用例")
    parser.add_argument("--case", default="", help="只跑这些编号，逗号分隔。会覆盖 --priority")
    parser.add_argument("--no-deps", action="store_true", help="不自动补依赖用例")
    parser.add_argument("--stress", type=int, default=0, help="加长并发图案和 Alltoall 压测，单位秒")
    parser.add_argument("--soak", type=int, default=0, help="把 TC-P0-08 的压测段跑这么多秒")
    parser.add_argument("--bytes", default="256M", help="P2P 拷贝大小，默认 256M")
    parser.add_argument("--log-dir", default="")
    parser.add_argument("--diag", default="diagnostics", help="diagnostics 可执行文件")
    parser.add_argument("--diag-index", type=int, default=0, help="diagnostics -i 的设备号，默认 0")
    parser.add_argument("--fabric-links", type=int, default=None, help="fabric 条数，覆盖配置里的通道数和 FABRIC_LINKS")
    fabric_group = parser.add_mutually_exclusive_group()
    fabric_group.add_argument(
        "--crosslink", default=None,
        help="crosslink.json、六个整数，或 auto（cs get 自动选口）。开跑前先检查 fabric，已设置则不改，未设置才 cs set",
    )
    fabric_group.add_argument("--no-fabric", action="store_true", help="这台机器没有 fabric，不调用 diagnostics，TC-P0-05 不按同 Switch 比例判失败")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--export-md", action="store_true")
    parser.add_argument("--build", action="store_true")
    return parser


def main(argv):
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()
    if args.export_md:
        write_exports()
        return 0
    if args.list:
        for line in format_case_list():
            print(line)
        return 0
    if args.build:
        path = ensure_pattern()
        if not path:
            sys.stderr.write("编译失败。需要 nvcc。\n")
            return 2
        print(path)
        return 0
    diag_cmd = None
    fabric_changed = False
    fabric_restore_failed = False
    suite_rc = 2
    try:
        if args.fabric_links is not None and args.fabric_links < 1:
            raise ValueError("fabric-links 至少为 1")
        if args.no_fabric:
            apply_fabric(False, args.fabric_links)
        elif args.crosslink:
            from comm.crosslink_fun import CROSSLINK_AUTO, classify_crosslink, fabric_is_set

            already = fabric_is_set(None, args.diag, local=True)
            if already and classify_crosslink(args.crosslink, empty_means="none") == CROSSLINK_AUTO:
                apply_fabric(True, args.fabric_links if args.fabric_links is not None else 1)
                print("fabric already set; skip cs set")
            else:
                count, path, indexes = parse_crosslink_arg(
                    args.crosslink, diag=args.diag, diag_index=args.diag_index,
                )
                apply_fabric(True, args.fabric_links if args.fabric_links is not None else count)
                if already:
                    print("fabric already set; skip cs set")
                else:
                    diag_cmd = diag_set_cmd(args.diag, args.diag_index, path, indexes)
                    if str(args.crosslink).strip().lower() == "auto" and indexes:
                        print("crosslink auto -> cs set %s" % " ".join(str(n) for n in indexes))
        else:
            apply_fabric(None, args.fabric_links)
    except (OSError, ValueError) as ex:
        sys.stderr.write("fabric 配置错误: %s\n" % ex)
        return 2
    if args.dry_run:
        selected = select_cases(args)
        for case in selected:
            print("DRY %s %s %s" % (case.id, case.pri, case.title))
        lines, _total = duration_lines(selected, args)
        for line in lines:
            print(line)
        print("fabric: %s" % fabric_label())
        print("FABRIC_LINKS: %s" % th("FABRIC_LINKS"))
        if diag_cmd:
            print("diag: %s" % " ".join(diag_cmd))
        return 0
    if not shutil.which("nvidia-smi"):
        sys.stderr.write("未找到 nvidia-smi。请在 8 卡 Linux 服务器上运行。\n")
        return 2

    ctx = Ctx(args)
    ctx.pattern = ensure_pattern()
    ctx.nccl = find_nccl()
    ctx.nvb = find_nvb()
    # 与 server_sanitytest 契约一致：YYYYMMDDHHMMSS（禁止 %Y%m%d_%H%M%S）
    try:
        from comm.logger import run_stamp
        stamp = run_stamp()
    except Exception:
        stamp = time.strftime("%Y%m%d%H%M%S")
    ctx.logdir = args.log_dir or os.path.join(ROOT, "logs", stamp)
    os.makedirs(ctx.logdir, exist_ok=True)
    latest = os.path.join(ROOT, "logs", "latest.txt")
    os.makedirs(os.path.dirname(latest), exist_ok=True)
    with open(latest, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(ctx.logdir + "\n")
    setup_run_logger(ctx.logdir)
    selected = select_cases(args)
    if not selected:
        sys.stderr.write("没有选中任何用例，不能判定通过。\n")
        return 2
    root = logging.getLogger(LOG_NAME)
    root.info(START_BANNER)
    root.info("switch stress test start")
    root.info("  log: %s" % ctx.logdir)
    root.info("  cases: %d" % len(selected))
    root.info("  NCCL_P2P_LEVEL: SYS")
    root.info("  fabric: %s" % fabric_label())
    root.info("  FABRIC_LINKS: %s" % th("FABRIC_LINKS"))
    # 与 net_perf 同口径：测带宽前尽量切 performance，失败不影响开跑
    cpu_saved = []
    try:
        from comm.cpu_governor import boost as _cpu_boost, restore as _cpu_restore
        cpu_saved = _cpu_boost(log=root.info)
    except Exception:
        cpu_saved = []
    try:
        if diag_cmd:
            root.info("  diag: %s" % " ".join(diag_cmd))
            ctx.begin("00_diag")
            code, diag_out = execute(ctx, diag_cmd, 180)
            ctx.end()
            from comm.crosslink_fun import confirm_fabric_applied, cs_set_failure_reason
            reason = cs_set_failure_reason(code, diag_out)
            if not reason:
                try:
                    confirm_fabric_applied(
                        root, args.diag, local=True, spec=str(args.crosslink or ""),
                    )
                except Exception as exc:
                    reason = str(exc)
            if reason:
                root.error("diagnostics 设置 fabric 失败: %s" % reason)
                fabric_changed = True
                return 2
            fabric_changed = True
        for line in duration_lines(selected, args)[0]:
            root.info(line)
        root.info(BANNER_END)
        capture_start(ctx)
        summary_path = os.path.join(ctx.logdir, "summary.tsv")
        counts = {"PASS": 0, "FAIL": 0, "SKIP": 0}
        with open(summary_path, "w", encoding="utf-8", newline="\n") as summary:
            summary.write("id\tpriority\tstatus\tdetail\n")
            for case in selected:
                ctx.begin(case.id)
                ctx.info(ITER_BANNER)
                ctx.info("Case %s: %s %s --------------------------------------------------- [start]" % (case.id, case.pri, case.title))
                ctx.info(ITER_BANNER)
                started = time.time()
                try:
                    result = case.fn(ctx)
                except KeyboardInterrupt:
                    ctx.end()
                    raise
                except Exception as ex:
                    result = fail("异常 %s" % ex)
                detail = result.detail.replace("\t", " ").replace("\n", " ")
                ctx.write("[%s] %s" % (result.status, detail))
                if not getattr(result, "shown", False):
                    line = "[%s] %s" % (result.status, detail)
                    if result.status == "FAIL":
                        ctx.error(line)
                    else:
                        ctx.info(line)
                elapsed = time.time() - started
                ctx.info(RESULT_BANNER.format(case=case.id))
                ctx.info("Case %s: %s ------------------------------------------- [%s]  %.0fs" % (
                    case.id, case.title, result.status, elapsed))
                if result.status == "FAIL":
                    ctx.error("failure detail: %s" % detail)
                ctx.info(BANNER_END)
                ctx.end()
                counts[result.status] = counts.get(result.status, 0) + 1
                summary.write("%s\t%s\t%s\t%s\n" % (case.id, case.pri, result.status, detail))
                summary.flush()

        root.info(SUMMARY_BANNER)
        root.info("success=%d, fail=%d, skip=%d" % (counts["PASS"], counts["FAIL"], counts["SKIP"]))
        root.info(BANNER_END)
        root.info(FINAL_SUMMARY_BANNER)
        root.info("success_total=%d, fail_total=%d, skip_total=%d, total=%d" % (
            counts["PASS"], counts["FAIL"], counts["SKIP"], len(selected)))
        root.info("  file: %s" % summary_path)
        root.info(BANNER_END)
        result_status = "FAIL" if counts["FAIL"] else "PASS"
        result_path = os.path.join(ctx.logdir, "RESULT.txt")
        with open(result_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(result_status + "\n")
            fh.write("success=%d\n" % counts["PASS"])
            fh.write("fail=%d\n" % counts["FAIL"])
            fh.write("skip=%d\n" % counts["SKIP"])
            fh.write("summary=%s\n" % summary_path)
        suite_rc = 1 if counts["FAIL"] else 0
    finally:
        try:
            from comm.cpu_governor import restore as _cpu_restore
            _cpu_restore(cpu_saved, log=root.info)
        except Exception:
            pass
        if fabric_changed:
            clear_cmd = [args.diag, "-i", str(args.diag_index), "cs", "clear"]
            try:
                code, _out = execute(ctx, clear_cmd, 180)
                root.info("restore fabric: cs clear rc=%s" % code)
                if code != 0:
                    fabric_restore_failed = True
            except Exception as exc:
                fabric_restore_failed = True
                root.error("restore fabric failed: %s" % exc)
    if fabric_restore_failed:
        result_path = os.path.join(ctx.logdir, "RESULT.txt")
        try:
            with open(result_path, "w", encoding="utf-8", newline="\n") as fh:
                fh.write("FAIL\n")
                fh.write("restore fabric failed\n")
        except OSError as exc:
            root.error("rewrite RESULT.txt failed: %s" % exc)
        if suite_rc == 0:
            return 1
    return suite_rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
