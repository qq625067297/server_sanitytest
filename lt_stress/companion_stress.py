# -*- coding: utf-8 -*-
"""Run switch NVMe and NIC stress beside a GPU stress suite.

Disk stress starts when switchinfo (or a live scan) finds NVMe under the
switch. Network stress starts when at least two of those NICs have carrier.
The network script itself still auto-pairs NICs on the whole machine.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time

GPU_SUITES = frozenset({
    "mixed_stress",
    "mixed_stress_kill",
    "multi_stress",
    "gpu_stab",
})

_DEFAULT_DURATION = {
    "multi_stress": 72 * 3600,
    "gpu_stab": 24 * 3600,
}


def parse_seconds(text) -> int:
    raw = str(text or "").strip().lower()
    if not raw:
        return 0
    mult = 1
    if raw.endswith("h"):
        mult, raw = 3600, raw[:-1]
    elif raw.endswith("m"):
        mult, raw = 60, raw[:-1]
    elif raw.endswith("s"):
        raw = raw[:-1]
    try:
        return max(0, int(float(raw) * mult))
    except ValueError:
        return 0


def suite_duration(suite, argv) -> int:
    found = None
    args = list(argv or [])
    for i, item in enumerate(args):
        if item == "--duration" and i + 1 < len(args):
            found = args[i + 1]
        elif str(item).startswith("--duration="):
            found = str(item).split("=", 1)[1]
    if found is not None:
        return parse_seconds(found)
    return int(_DEFAULT_DURATION.get(suite, 0))


def _carrier_up(bdf: str) -> bool:
    base = "/sys/bus/pci/devices/%s/net" % bdf
    if not os.path.isdir(base):
        return False
    for name in os.listdir(base):
        path = os.path.join(base, name, "carrier")
        try:
            with open(path, "r", encoding="utf-8") as fh:
                if fh.read().strip() == "1":
                    return True
        except OSError:
            continue
    return False


def plan_companions(switchinfo: str = "") -> dict:
    from comm.switch_endpoints import discover, select_nvme_disks

    disks = []
    disk_error = ""
    try:
        disks = select_nvme_disks([], switchinfo)
    except Exception as exc:
        disk_error = str(exc)
    nics = discover("net", switchinfo)
    live = [bdf for bdf in nics if _carrier_up(bdf)]
    return {
        "disks": disks,
        "disk_error": disk_error,
        "nics": nics,
        "nics_up": live,
        "run_disk": bool(disks) and not disk_error,
        "run_net": len(live) >= 2,
    }


def _popen(cmd, log_path, cwd=None, env=None):
    os.makedirs(os.path.dirname(log_path) or ".", exist_ok=True)
    fp = open(log_path, "a", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        cmd, cwd=cwd, env=env, stdout=fp, stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    return proc, fp


def _stop(proc):
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        proc.terminate()
    try:
        proc.wait(timeout=20)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        proc.wait(timeout=10)


def _device_loss(plan: dict) -> str:
    """Only watch devices that this run actually started stressing."""
    if plan.get("run_disk"):
        for disk in plan.get("disks") or []:
            path = disk.get("path") or ""
            name = disk.get("name") or path
            if path and not os.path.exists(path):
                return "掉盘: %s" % name
            bdf = disk.get("bdf") or ""
            if bdf and not os.path.isdir("/sys/bus/pci/devices/%s" % bdf):
                return "掉盘: %s" % (bdf or name)
    if plan.get("run_net"):
        for bdf in plan.get("nics_up") or []:
            if not os.path.isdir("/sys/bus/pci/devices/%s" % bdf) or not _carrier_up(bdf):
                return "网卡掉线: %s" % bdf
    return ""


def _companion_failed(name, proc, extra, duration) -> str:
    rc = proc.poll()
    if rc is None:
        return ""
    if name == "nvme" and _summary_failed(os.path.join(extra, "summary.json")):
        return "nvme rc=%s" % rc
    if rc != 0:
        return "%s rc=%s" % (name, rc)
    if name == "nvme" and duration > 0 and not os.path.isfile(os.path.join(extra, "summary.json")):
        return "nvme 没有写出结果"
    return ""


def _log_failed(path: str) -> bool:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return False
    return "FAIL" in text or "失败" in text


def run_gpu_with_companions(
    gpu_cmd,
    *,
    suite,
    suite_argv,
    log_dir,
    repo_root,
    switchinfo="",
    cwd=None,
    env=None,
    logger=None,
) -> int:
    """Run the GPU suite and, when devices allow, disk and NIC stress with it."""
    if suite not in GPU_SUITES:
        return int(subprocess.run(gpu_cmd, cwd=cwd, env=env, check=False).returncode)

    duration = suite_duration(suite, suite_argv)
    try:
        plan = plan_companions(switchinfo)
    except Exception as exc:
        plan = {
            "disks": [], "disk_error": str(exc), "nics": [], "nics_up": [],
            "run_disk": False, "run_net": False,
        }
        if logger:
            logger.error("companion discover failed: %s", exc)
        os.makedirs(log_dir, exist_ok=True)
        with open(os.path.join(log_dir, "plan.json"), "w", encoding="utf-8") as fh:
            json.dump(plan, fh, indent=2, ensure_ascii=False)
        gpu_rc = int(subprocess.run(gpu_cmd, cwd=cwd, env=env, check=False).returncode)
        return gpu_rc or 1
    os.makedirs(log_dir, exist_ok=True)
    with open(os.path.join(log_dir, "plan.json"), "w", encoding="utf-8") as fh:
        json.dump({"duration": duration, **plan}, fh, indent=2, ensure_ascii=False)
    if logger:
        logger.info(
            "companion plan suite=%s duration=%ss disk=%s net=%s",
            suite, duration or "follow-gpu",
            "yes" if plan["run_disk"] else "no",
            "yes" if plan["run_net"] else "no",
        )
    if plan.get("disk_error") and logger:
        logger.warning("companion disk discover: %s", plan["disk_error"])

    children = []
    if plan["run_disk"]:
        disk_log = os.path.join(log_dir, "nvme")
        os.makedirs(disk_log, exist_ok=True)
        runtime = duration if duration > 0 else 86400
        cmd = [
            sys.executable, os.path.join(repo_root, "nvme_perf", "run_nvme_perf.py"),
            "--mode", "stress", "--together",
            "--stress-runtime", str(runtime),
            "--log-dir", disk_log,
        ]
        if switchinfo:
            cmd.extend(["--switchinfo", switchinfo])
        proc, fp = _popen(cmd, os.path.join(log_dir, "nvme.log"), env=env)
        children.append(("nvme", proc, fp, disk_log))

    if plan["run_net"]:
        stress = duration if duration > 0 else 86400
        net_dir = os.path.join(repo_root, "net_perf")
        cmd = [
            "/bin/bash", os.path.join(net_dir, "perf_test.sh"),
            "net", "--stress", str(stress),
        ]
        proc, fp = _popen(cmd, os.path.join(log_dir, "net.log"), cwd=net_dir, env=env)
        children.append(("net", proc, fp, ""))

    # No companion: keep the GPU suite as a normal child, same as before.
    # With companions, use a new session so a companion failure can stop the suite tree.
    gpu = subprocess.Popen(
        gpu_cmd, cwd=cwd, env=env, shell=isinstance(gpu_cmd, str),
        start_new_session=bool(children),
    )
    stop_reason = ""
    try:
        while gpu.poll() is None:
            if children:
                lost = _device_loss(plan)
                if lost:
                    stop_reason = lost
                    break
                for name, proc, _fp, extra in children:
                    why = _companion_failed(name, proc, extra, duration)
                    if why:
                        stop_reason = why
                        break
                if stop_reason:
                    break
            time.sleep(2)
        if stop_reason:
            if logger:
                logger.error("companion stop: %s", stop_reason)
            if children:
                _stop(gpu)
            else:
                gpu.terminate()
            for _name, proc, _fp, _extra in children:
                _stop(proc)
        gpu_rc = int(gpu.wait())
    finally:
        if gpu.poll() is None:
            if children:
                _stop(gpu)
            else:
                gpu.terminate()
    if gpu_rc != 0:
        for _name, proc, _fp, _extra in children:
            _stop(proc)

    if stop_reason and gpu_rc == 0:
        gpu_rc = 1
    companion_rc = 1 if stop_reason else 0
    wait_s = (duration + 1800) if duration > 0 else 5
    deadline = time.time() + wait_s
    notes = []
    for name, proc, fp, extra in children:
        remaining = max(1, int(deadline - time.time()))
        try:
            rc = proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            _stop(proc)
            rc = proc.returncode
            if duration <= 0 and not _log_failed(os.path.join(log_dir, "%s.log" % name)):
                rc = 0
            else:
                rc = rc if rc not in (None, 0) else 1
                notes.append("%s stopped before result" % name)
        if name == "nvme":
            summary = os.path.join(extra, "summary.json")
            if duration > 0 and not os.path.isfile(summary):
                rc = 1
            elif _summary_failed(summary):
                rc = 1
        if rc not in (0, None):
            companion_rc = rc or 1
            notes.append("%s rc=%s" % (name, rc))
        fp.close()

    result = {
        "gpu_rc": gpu_rc,
        "companion_rc": companion_rc,
        "stop_reason": stop_reason,
        "notes": notes,
        "plan": plan,
    }
    with open(os.path.join(log_dir, "result.json"), "w", encoding="utf-8") as fh:
        json.dump(result, fh, indent=2, ensure_ascii=False)
    if logger:
        logger.info("companion result gpu_rc=%s companion_rc=%s %s", gpu_rc, companion_rc, "; ".join(notes))
    if gpu_rc != 0:
        return gpu_rc
    return companion_rc


def _summary_failed(path: str) -> bool:
    if not path or not os.path.isfile(path):
        return False
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return True
    if data.get("skipped"):
        return False
    return data.get("pass") is False


def main(argv=None):
    import argparse
    import json as _json

    parser = argparse.ArgumentParser(description="GPU 压测期间并行盘和网络压测")
    parser.add_argument("--suite", required=True)
    parser.add_argument("--suite-argv", default="[]")
    parser.add_argument("--log-dir", required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--switchinfo", default="")
    parser.add_argument("--cwd", default="")
    parser.add_argument("gpu_cmd", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    gpu_cmd = list(args.gpu_cmd or [])
    if gpu_cmd and gpu_cmd[0] == "--":
        gpu_cmd = gpu_cmd[1:]
    if not gpu_cmd:
        parser.error("missing GPU command")
    switchinfo = args.switchinfo if args.switchinfo and os.path.isfile(args.switchinfo) else ""
    rc = run_gpu_with_companions(
        gpu_cmd,
        suite=args.suite,
        suite_argv=_json.loads(args.suite_argv),
        log_dir=args.log_dir,
        repo_root=args.repo,
        switchinfo=switchinfo,
        cwd=args.cwd or None,
        env=os.environ.copy(),
    )
    return rc


if __name__ == "__main__":
    sys.exit(main())
