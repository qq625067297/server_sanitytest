#!/usr/bin/env python3
"""NVMe read/write performance and stability test with data verify.

Runs on the DUT. Default disks are every non-OS NVMe namespace under a switch.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import time
import tempfile
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from comm.switch_endpoints import (  # noqa: E402
    mounted_targets,
    select_nvme_disks,
)


PERF_JOBS = (
    ("seq_read", "read", "128k"),
    ("seq_write", "write", "128k"),
    ("rand_read", "randread", "4k"),
    ("rand_write", "randwrite", "4k"),
)


def _target_for(disk):
    """Return (path, is_file, cleanup_path). Never write the OS disk."""
    mounts = mounted_targets(disk["name"])
    if not mounts:
        node = "/sys/class/block/%s" % disk["name"]
        holders = node + "/holders"
        try:
            from comm.sysfs_timed import sysfs_isdir, sysfs_listdir
            blocked = (
                not stat.S_ISBLK(os.stat(disk["path"]).st_mode)
                or not sysfs_isdir(holders)
                or bool(sysfs_listdir(holders))
                or any(
                    name.startswith(disk["name"] + "p") and name[len(disk["name"]) + 1:].isdigit()
                    for name in sysfs_listdir(node)
                )
            )
        except TimeoutError as exc:
            raise RuntimeError("拒绝裸写状态未知的盘：%s" % disk["name"]) from exc
        if blocked:
            raise RuntimeError("拒绝裸写存在分区、活动卷或状态未知的盘：%s" % disk["name"])
        with open("/proc/swaps", encoding="utf-8") as fh:
            if any(os.path.realpath(row.split()[0]) == disk["path"] for row in fh if row.strip()):
                raise RuntimeError("拒绝写入活动交换盘：%s" % disk["name"])
        return disk["path"], False, ""
    # Prefer a writable data mount; refuse if the only mount is a system path.
    for mount in mounts:
        if mount in ("/", "/boot", "/boot/efi"):
            raise RuntimeError("%s 挂在系统路径 %s，拒绝写入" % (disk["name"], mount))
    mount = mounts[0]
    fd, path = tempfile.mkstemp(prefix=".nvme_perf_", dir=mount)
    os.close(fd)
    return path, True, path


def _fio_json(path, rw, bs, runtime, verify, size_mb):
    cmd = [
        "fio", "--name=nvme", "--filename=%s" % path,
        "--rw=%s" % rw, "--bs=%s" % bs, "--iodepth=32",
        "--direct=1", "--ioengine=libaio", "--group_reporting",
        "--output-format=json",
    ]
    if size_mb <= 0 or runtime <= 0:
        raise ValueError("测试范围和时长必须为正")
    cmd.append("--size=%sm" % int(size_mb))
    if verify:
        # 先写整个有界范围再由 fio 回读，避免校验未写过的随机块。
        cmd.extend([
            "--verify=crc32c", "--do_verify=1", "--verify_fatal=1",
            "--rw=randwrite",
        ])
    else:
        cmd.extend(["--time_based", "--runtime=%s" % int(runtime)])
    deadline = time.monotonic() + runtime
    while True:
        metric = _fio_result(cmd, max(1, deadline - time.monotonic()) + 90, verify)
        if not verify or time.monotonic() >= deadline:
            return metric


def _fio_result(cmd, timeout, verify):
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError("fio rc=%s: %s" % (proc.returncode, (proc.stderr or proc.stdout)[-400:]))
    data = json.loads(proc.stdout)
    job = (data.get("jobs") or [{}])[0]
    if job.get("error") or not any((job.get(k) or {}).get("io_bytes", 0) for k in ("read", "write")):
        raise RuntimeError("fio 未完成有效 I/O 或报告错误：%s" % job.get("error"))
    if verify and not all((job.get(k) or {}).get("io_bytes", 0) > 0 for k in ("read", "write")):
        raise RuntimeError("fio 缺少写入或回读字节证据")
    read_bw = float((job.get("read") or {}).get("bw") or 0)  # KiB/s
    write_bw = float((job.get("write") or {}).get("bw") or 0)
    read_iops = float((job.get("read") or {}).get("iops") or 0)
    write_iops = float((job.get("write") or {}).get("iops") or 0)
    return {
        "engine": "fio",
        "read_mib_s": round(read_bw / 1024.0, 2),
        "write_mib_s": round(write_bw / 1024.0, 2),
        "read_iops": round(read_iops, 1),
        "write_iops": round(write_iops, 1),
    }


def _py_rw(path, write, runtime, verify, size_mb):
    block = 1024 * 1024
    limit = max(1, int(size_mb or 256)) * 1024 * 1024
    start = time.monotonic()
    deadline = start + max(1, int(runtime))
    done = 0
    digest = hashlib.sha256()
    with open(path, "r+b" if write else "rb", buffering=0) as fh:
        while time.monotonic() < deadline:
            pos = done % limit
            if write:
                payload = hashlib.sha256(("%s:%s" % (path, pos)).encode()).digest() * (block // 32)
                fh.seek(pos)
                if fh.write(payload) != block:
                    raise RuntimeError("短写：%s offset=%s" % (path, pos))
                digest.update(payload)
            else:
                fh.seek(pos)
                chunk = fh.read(block)
                if len(chunk) != block:
                    raise RuntimeError("提前 EOF：%s offset=%s" % (path, pos))
                digest.update(chunk)
            done += block
        if write and verify:
            fh.flush()
            os.fsync(fh.fileno())
            fh.seek(0)
            left = min(done, limit)
            offset = 0
            while left > 0:
                if time.monotonic() > deadline + 60:
                    raise TimeoutError("NVMe 回读校验超时")
                chunk = fh.read(min(block, left))
                expect = hashlib.sha256(("%s:%s" % (path, offset)).encode()).digest() * (block // 32)
                if not chunk or chunk != expect[:len(chunk)]:
                    raise RuntimeError("数据校验失败: %s offset=%s" % (path, offset))
                offset += len(chunk)
                left -= len(chunk)
    elapsed = max(0.001, time.monotonic() - start)
    mib = (done / (1024.0 * 1024.0)) / elapsed
    key = "write_mib_s" if write else "read_mib_s"
    return {"engine": "python", key: round(mib, 2), "bytes": done}


RAW_STRESS_MB = 4096


def _size_mb_for(disk, path, is_file, size_mb):
    """Mounted files keep the requested size. Raw namespaces use a larger bounded range."""
    want = max(1, int(size_mb or 256))
    if is_file:
        return want
    want = max(want, RAW_STRESS_MB)
    try:
        size_path = str(Path("/sys/class/block") / disk["name"] / "size")
        proc = subprocess.run(
            [sys.executable, "-c",
             "import sys; sys.stdout.write(open(sys.argv[1], encoding='utf-8').read())",
             size_path],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=5, text=True,
        )
        if proc.returncode != 0:
            raise OSError("nvme size read failed")
        sectors = int((proc.stdout or "").strip())
        device_mb = max(1, sectors * 512 // (1024 * 1024))
        return min(want, device_mb)
    except (OSError, ValueError):
        return want


def _companion_rw(path, size_mb, stop_file):
    """Keep writing until the companion stop file, then read back the written range."""
    block = 1024 * 1024
    limit = max(1, int(size_mb or 256)) * 1024 * 1024
    start = time.monotonic()
    done = 0
    with open(path, "r+b", buffering=0) as fh:
        while not os.path.exists(stop_file):
            pos = done % limit
            payload = hashlib.sha256(("%s:%s" % (path, pos)).encode()).digest() * (block // 32)
            fh.seek(pos)
            if fh.write(payload) != block:
                raise RuntimeError("短写：%s offset=%s" % (path, pos))
            done += block
        if done < block:
            raise RuntimeError("停止前没有完成写入：%s" % path)
        fh.flush()
        os.fsync(fh.fileno())
        fh.seek(0)
        left = min(done, limit)
        offset = 0
        deadline = time.monotonic() + 120
        while left > 0:
            if time.monotonic() > deadline:
                raise TimeoutError("NVMe 回读校验超时")
            chunk = fh.read(min(block, left))
            expect = hashlib.sha256(("%s:%s" % (path, offset)).encode()).digest() * (block // 32)
            if not chunk or chunk != expect[:len(chunk)]:
                raise RuntimeError("数据校验失败: %s offset=%s" % (path, offset))
            offset += len(chunk)
            left -= len(chunk)
    elapsed = max(0.001, time.monotonic() - start)
    return {"engine": "python-companion", "write_mib_s": round((done / (1024.0 * 1024.0)) / elapsed, 2),
            "bytes": done}


def run_one(disk, rw, bs, runtime, verify, size_mb):
    path, is_file, cleanup = _target_for(disk)
    try:
        size_mb = _size_mb_for(disk, path, is_file, size_mb)
        if is_file:
            with open(path, "wb") as fh:
                fh.truncate(max(1, int(size_mb or 256)) * 1024 * 1024)
        if shutil.which("fio"):
            return _fio_json(path, rw, bs, runtime, verify, size_mb)
        if verify:
            return _py_rw(path, True, runtime, True, size_mb)
        return _py_rw(path, rw in ("write", "randwrite", "randrw"), runtime, False, size_mb)
    finally:
        if cleanup and os.path.isfile(cleanup):
            try:
                os.remove(cleanup)
            except OSError:
                pass


def run_companion_group(disks, size_mb, stop_file):
    results = []
    errors = []

    def _one(disk):
        path, is_file, cleanup = _target_for(disk)
        try:
            use_mb = _size_mb_for(disk, path, is_file, size_mb)
            if is_file or not os.path.exists(path):
                with open(path, "wb") as fh:
                    fh.truncate(use_mb * 1024 * 1024)
            elif not is_file:
                pass
            metric = _companion_rw(path, use_mb, stop_file)
            metric.update({"disk": disk["name"], "bdf": disk["bdf"], "job": "verify"})
            return metric
        finally:
            if cleanup and os.path.isfile(cleanup):
                try:
                    os.remove(cleanup)
                except OSError:
                    pass

    with ThreadPoolExecutor(max_workers=max(1, len(disks))) as pool:
        futs = [pool.submit(_one, disk) for disk in disks]
        for fut in as_completed(futs):
            try:
                results.append(fut.result())
            except Exception as exc:
                errors.append(str(exc))
    return results, errors


def run_group(disks, jobs, runtime, verify, size_mb, parallel):
    results = []
    errors = []

    def _one(disk, job):
        name, rw, bs = job
        metric = run_one(disk, rw, bs, runtime, verify, size_mb)
        metric.update({"disk": disk["name"], "bdf": disk["bdf"], "job": name})
        return metric

    def _disk_jobs(disk):
        rows = []
        errs = []
        for job in jobs:
            try:
                rows.append(_one(disk, job))
            except Exception as exc:
                errs.append("%s %s: %s" % (disk["name"], job[0], exc))
        return rows, errs

    if parallel and len(disks) > 1:
        with ThreadPoolExecutor(max_workers=len(disks)) as pool:
            futs = [pool.submit(_disk_jobs, disk) for disk in disks]
            for fut in as_completed(futs):
                try:
                    rows, errs = fut.result()
                except Exception as exc:
                    errors.append(str(exc))
                    continue
                results.extend(rows)
                errors.extend(errs)
    else:
        for disk in disks:
            rows, errs = _disk_jobs(disk)
            results.extend(rows)
            errors.extend(errs)
    return results, errors


def main(argv=None):
    parser = argparse.ArgumentParser(description="Switch NVMe 读写性能和稳定性测试")
    parser.add_argument("--disk", action="append", default=[], help="nvmeXnY、/dev/nvmeXnY 或 BDF，可重复")
    parser.add_argument("--mode", choices=("perf", "stress", "all"), default="all")
    parser.add_argument("--runtime", type=int, default=20, help="性能项秒数")
    parser.add_argument("--stress-runtime", type=int, default=300, help="稳定性秒数")
    parser.add_argument(
        "--together", action="store_true",
        help="稳定性阶段所有盘同时跑；一块盘时仍按单盘",
    )
    parser.add_argument("--size-mb", type=int, default=256, help="挂载盘上测试文件大小")
    parser.add_argument("--switchinfo", default="", help="switchinfo_std.json")
    parser.add_argument("--log-dir", default=".", help="summary.json 目录")
    args = parser.parse_args(argv)
    if min(args.size_mb, args.runtime, args.stress_runtime) <= 0:
        parser.error("测试范围和时长必须为正")

    os.makedirs(args.log_dir, exist_ok=True)
    summary = {"pass": False, "disks": [], "cases": [], "errors": []}
    try:
        disks = select_nvme_disks(args.disk, args.switchinfo)
    except ValueError as exc:
        summary["errors"].append(str(exc))
        _write(args.log_dir, summary)
        print(str(exc), file=sys.stderr)
        return 2
    summary["disks"] = disks
    if not disks:
        summary["skipped"] = True
        summary["pass"] = True
        summary["errors"].append("switch 下没有可测 NVMe 盘")
        _write(args.log_dir, summary)
        print("SKIP: switch 下没有可测 NVMe 盘")
        return 0

    errors = []
    cases = []
    if args.mode in ("perf", "all"):
        rows, err = run_group(disks, PERF_JOBS, args.runtime, False, args.size_mb, False)
        cases.append({"item_id": "nvme.single.perf", "status": "FAIL" if err else "PASS", "rows": rows})
        errors.extend(err)
        if len(disks) > 1:
            rows, err = run_group(disks, PERF_JOBS, args.runtime, False, args.size_mb, True)
            cases.append({"item_id": "nvme.multi.perf", "status": "FAIL" if err else "PASS", "rows": rows})
            errors.extend(err)
    if args.mode in ("stress", "all"):
        stress_jobs = (("verify", "randrw", "4k"),)
        if args.together:
            parallel = len(disks) > 1
            stop_file = os.environ.get("COMPANION_STOP_FILE")
            if stop_file:
                rows, err = run_companion_group(disks, args.size_mb, stop_file)
            else:
                rows, err = run_group(disks, stress_jobs, args.stress_runtime, True, args.size_mb, parallel)
            item = "nvme.multi.stress" if parallel else "nvme.single.stress"
            cases.append({"item_id": item, "status": "FAIL" if err else "PASS", "rows": rows})
            errors.extend(err)
        else:
            rows, err = run_group(disks, stress_jobs, args.stress_runtime, True, args.size_mb, False)
            cases.append({"item_id": "nvme.single.stress", "status": "FAIL" if err else "PASS", "rows": rows})
            errors.extend(err)
            if len(disks) > 1:
                rows, err = run_group(disks, stress_jobs, args.stress_runtime, True, args.size_mb, True)
                cases.append({"item_id": "nvme.multi.stress", "status": "FAIL" if err else "PASS", "rows": rows})
                errors.extend(err)
    summary["cases"] = cases
    summary["errors"] = errors
    summary["pass"] = not errors
    _write(args.log_dir, summary)
    for case in cases:
        print("%s %s" % (case["item_id"], case["status"]))
    for err in errors:
        print("FAIL %s" % err, file=sys.stderr)
    return 0 if summary["pass"] else 1


def _write(log_dir, summary):
    path = os.path.join(log_dir, "summary.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2, ensure_ascii=False)


if __name__ == "__main__":
    sys.exit(main())
