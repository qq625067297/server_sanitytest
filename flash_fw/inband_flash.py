#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""In-band firmware refresh (diagnostics ``dl fw`` + ``toggle fw``).

Uses package-root ``fw_image*.bin`` shared by all switches. Out-of-band
``flashfw_main`` continues to burn ``all_image*.bin`` over UART.
"""
from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
from typing import List, Optional, Sequence, Tuple

from comm.ssh_ops import callcmd, remotecmd, remotecp

# Prefer fw_image*.bin; fw.bin is a last-resort alias.
_FW_IMAGE_NAME_RE = re.compile(r"^fw_image.*\.bin$", re.I)
_FW_BIN_NAME_RE = re.compile(r"^fw\.bin$", re.I)
_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)\.(\d+)")
# Release packages are often named ..._20261014.tar.gz (no dotted FW version).
_DATE_STAMP_RE = re.compile(r"(?:^|[^0-9])(20\d{6})(?:[^0-9]|$)")


def parse_fw_version(text) -> Optional[Tuple[int, int, int, int]]:
    m = _VERSION_RE.search(str(text or ""))
    if not m:
        return None
    return tuple(int(m.group(i)) for i in range(1, 5))


def parse_release_stamp(text) -> Optional[int]:
    """YYYYMMDD int from archive/image name, or None."""
    m = _DATE_STAMP_RE.search(str(text or ""))
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


def version_str(ver: Optional[Sequence[int]]) -> str:
    if not ver:
        return ""
    return ".".join("%02d" % int(x) for x in ver)


def read_version_from_fw_bin(image_path: str) -> Optional[str]:
    """Read dotted FW version from ``fw_image*.bin`` / ``all_image*.bin``.

    Layout:
    - ``fw_image``: ASCII banner at offset 0 (e.g. ``yunduv.01.00.53.21...``).
    - ``all_image``: header + spl + fw_image; version stays at ``0x1000``
      (same as out-of-band ``flashfw_main.IMAGE_VERSION_OFFSET``). Do not
      change that offset.
    """
    path = str(image_path or "")
    if not path or not os.path.isfile(path):
        return None
    base = os.path.basename(path).lower()
    is_all = "all_image" in base
    is_fw = (not is_all) and ("fw_image" in base or base == "fw.bin")

    def _from_raw(raw: bytes) -> Optional[str]:
        if not raw:
            return None
        text = raw.split(b"\x00", 1)[0].decode("ascii", errors="ignore")
        text = "".join(ch for ch in text if ch.isprintable()).strip()
        if not text:
            return None
        m = _VERSION_RE.search(text)
        return m.group(0) if m else None

    try:
        with open(path, "rb") as fh:
            if is_all:
                fh.seek(0x1000)
                return _from_raw(fh.read(64))
            if is_fw:
                return _from_raw(fh.read(128))
            # Unknown name: try fw_image head, then all_image offset.
            head = fh.read(128)
            fh.seek(0x1000)
            mid = fh.read(64)
    except OSError:
        return None
    return _from_raw(head) or _from_raw(mid)


def find_fw_image_bin(extract_dir: str) -> str:
    """Pick the in-band image: ``fw_image*.bin``, else ``fw.bin``.

    Prefer the shallowest match; among equals, prefer exact ``fw_image.bin``,
    then shortest name.
    """
    root = os.path.abspath(extract_dir)
    if not os.path.isdir(root):
        raise FileNotFoundError("extract dir missing: %s" % root)

    primary: List[Tuple[int, str, str]] = []
    fallback: List[Tuple[int, str, str]] = []
    for dirpath, _dirs, files in os.walk(root):
        depth = dirpath.count(os.sep)
        for name in files:
            low = name.lower()
            if "encrypt" in low:
                continue
            path = os.path.join(dirpath, name)
            if _FW_IMAGE_NAME_RE.match(name):
                primary.append((depth, name.lower(), path))
            elif _FW_BIN_NAME_RE.match(name):
                fallback.append((depth, name.lower(), path))

    def _pick(cands: List[Tuple[int, str, str]]) -> Optional[str]:
        if not cands:
            return None
        cands = sorted(
            cands,
            key=lambda t: (
                t[0],
                0 if t[1] == "fw_image.bin" else 1,
                len(t[1]),
                t[1],
            ),
        )
        return cands[0][2]

    hit = _pick(primary) or _pick(fallback)
    if not hit:
        raise FileNotFoundError(
            "no fw_image*.bin (or fw.bin) under %s" % extract_dir
        )
    return hit


def _extract_archive_to(logger, archive_path: str, extract_dir: str, release: str = "release") -> str:
    from flash_fw.flashfw_main import (
        _is_fw_archive, md5_required_for_release, release_for_local_archive, verify_fw_md5,
    )

    archive_path = os.path.abspath(str(archive_path))
    if not os.path.isfile(archive_path) or not _is_fw_archive(archive_path):
        raise FileNotFoundError("firmware archive not found: %s" % archive_path)
    callcmd(
        logger,
        "rm -rf %s; mkdir -p %s"
        % (shlex.quote(extract_dir), shlex.quote(extract_dir)),
    )
    if archive_path.lower().endswith(".zip"):
        ret, msg = callcmd(
            logger,
            "unzip -oq %s -d %s"
            % (shlex.quote(archive_path), shlex.quote(extract_dir)),
        )
    else:
        ret, msg = callcmd(
            logger,
            "tar xf %s -C %s"
            % (shlex.quote(archive_path), shlex.quote(extract_dir)),
        )
    if not ret:
        raise RuntimeError("extract failed: %s (%s)" % (archive_path, msg))
    kind = release_for_local_archive(archive_path, release, logger)
    verify_fw_md5(
        logger, extract_dir, required=md5_required_for_release(kind),
    )
    return extract_dir


def _is_fw_bin_path(path: str) -> bool:
    return str(path or "").lower().endswith(".bin")


def prepare_inband_package(
    logger,
    archive_path: str,
    *,
    run_dir: str,
    label: str,
    release: str = "release",
) -> Tuple[str, str, Tuple[int, int, int, int]]:
    """Prepare local ``fw_image`` for in-band flash.

    ``archive_path`` may be:
    - a release archive (``.tar.gz`` / ``.zip`` …) → extract, pick ``fw_image*.bin``;
    - a bare ``.bin`` (``fw_image*.bin`` / ``fw.bin`` / other) → use as shared image.
    """
    src = os.path.abspath(str(archive_path or ""))
    if not src or not os.path.isfile(src):
        raise FileNotFoundError("fw package/image not found: %s" % archive_path)

    if _is_fw_bin_path(src):
        # Same file for all switches; copy into run_dir so later rounds stay stable.
        dest_dir = os.path.join(run_dir, "inband_%s" % label)
        os.makedirs(dest_dir, exist_ok=True)
        fw_bin = os.path.join(dest_dir, os.path.basename(src))
        if os.path.abspath(src) != os.path.abspath(fw_bin):
            shutil.copy2(src, fw_bin)
        else:
            fw_bin = src
        ver_text = read_version_from_fw_bin(fw_bin)
        ver = parse_fw_version(ver_text) or parse_fw_version(os.path.basename(src))
        if not ver:
            raise RuntimeError(
                "cannot parse FW version from bin %s" % src
            )
        logger.info(
            "[inband] bin %s → image=%s version=%s (shared all switches)",
            src, fw_bin, version_str(ver),
        )
        return fw_bin, version_str(ver), ver

    extract_dir = os.path.join(run_dir, "inband_%s" % label)
    _extract_archive_to(logger, src, extract_dir, release=release)
    fw_bin = find_fw_image_bin(extract_dir)
    ver_text = read_version_from_fw_bin(fw_bin)
    ver = parse_fw_version(ver_text) or parse_fw_version(os.path.basename(src))
    if not ver:
        raise RuntimeError(
            "cannot parse FW version from %s (image=%s)" % (src, fw_bin)
        )
    logger.info(
        "[inband] package %s → image=%s version=%s stamp=%s",
        src, fw_bin, version_str(ver),
        parse_release_stamp(os.path.basename(src)),
    )
    return fw_bin, version_str(ver), ver


def prepare_inband_path(
    logger,
    path: str,
    *,
    run_dir: str,
    label: str,
    release: str = "release",
) -> Tuple[str, str, Tuple[int, int, int, int]]:
    """Resolve one ``--fw-image-pathN`` / ``--fw-tar`` entry to a local fw bin."""
    return prepare_inband_package(
        logger, path, run_dir=run_dir, label=label, release=release,
    )


def list_svn_archives(logger, platform: str, projectname: str, release: str) -> List[str]:
    """Return SVN-relative paths under the product release directory."""
    from flash_fw import flashfw_main as ff

    product, kw, _fmt = ff._fw_ctx(platform, projectname, release_type=release)
    full_url = "%s%s" % (ff.svn_url, kw["svn_path"].lstrip("/"))
    logger.info("[inband-svn] list %s", full_url)
    ret, msg = callcmd(logger, "svn list %s" % shlex.quote(full_url))
    if not ret:
        raise RuntimeError("svn list failed: %s" % full_url)
    out = []
    for line in (msg or "").splitlines():
        name = line.strip().rstrip("/")
        if not name:
            continue
        low = name.lower()
        if "fpga" in low or "emu" in low:
            continue
        if not any(low.endswith(s) for s in (".tar.gz", ".tgz", ".tar", ".zip")):
            continue
        if projectname and projectname.lower() not in low:
            continue
        rel = "%s/%s" % (kw["svn_path"].rstrip("/"), name)
        out.append(rel)
    logger.info("[inband-svn] %s archive(s) listed", len(out))
    return out


def _svn_export_archive(logger, rel_path: str, dest_file: str) -> str:
    from flash_fw import flashfw_main as ff

    parent = os.path.dirname(dest_file) or "."
    os.makedirs(parent, exist_ok=True)
    if os.path.isdir(dest_file):
        shutil.rmtree(dest_file, ignore_errors=True)
    elif os.path.isfile(dest_file):
        os.remove(dest_file)
    ret, msg = callcmd(
        logger,
        "svn export %s%s %s"
        % (ff.svn_url, rel_path, shlex.quote(dest_file)),
    )
    if not ret or not os.path.isfile(dest_file):
        raise RuntimeError("svn export failed: %s (%s)" % (rel_path, msg))
    return dest_file


def pick_latest_svn_rel(
    logger,
    listed: Sequence[str],
    *,
    run_dir: Optional[str] = None,
) -> str:
    """Choose the newest archive from ``svn list``.

    Release tarballs are usually dated (``..._20261014.tar.gz``), while only
    some names embed ``01.00.xx.xx``. Prefer the newest YYYYMMDD stamp; break
    ties with dotted version in the name, then basename.
    """
    if not listed:
        raise RuntimeError("no svn archives to pick as latest")

    def _key(rel: str):
        base = os.path.basename(rel)
        stamp = parse_release_stamp(base) or 0
        ver = parse_fw_version(base) or (0, 0, 0, 0)
        return (stamp, ver, base.lower())

    best_rel = max(listed, key=_key)
    logger.info(
        "[inband] svn latest: %s (stamp=%s ver_in_name=%s)",
        best_rel,
        parse_release_stamp(os.path.basename(best_rel)),
        version_str(parse_fw_version(os.path.basename(best_rel))) or "-",
    )
    return best_rel


def resolve_new_archive(
    logger,
    *,
    fw_tar: Optional[str],
    git_or_svn: Optional[str],
    platform: str,
    projectname: str,
    release: str,
    run_dir: str,
) -> str:
    """Local path to the under-test release archive.

    ``--fw-tar`` wins. Otherwise pull the **latest** package from SVN
    (``mode=once`` / ``mode=cycle`` 相同：不写 fw-tar 就用 SVN 最新当新版本).
    """
    if fw_tar:
        path = os.path.abspath(str(fw_tar))
        if not os.path.isfile(path):
            raise FileNotFoundError("fw_tar not found: %s" % path)
        return path

    source = str(git_or_svn or "svn").strip().lower()
    if source != "svn":
        raise RuntimeError(
            "in-band new version needs --fw-tar or git_or_svn=svn "
            "(got %r); git compile packages are out-of-band all_image only" % source
        )

    listed = list_svn_archives(logger, platform, projectname, release)
    if not listed:
        raise RuntimeError("no svn firmware archives for new version")
    chosen = pick_latest_svn_rel(logger, listed, run_dir=run_dir)
    dest = os.path.join(run_dir, "svn_new", os.path.basename(chosen))
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    logger.info("[inband] new version from svn (no --fw-tar): %s", chosen)
    return _svn_export_archive(logger, chosen, dest)


def resolve_old_archive(
    logger,
    *,
    new_ver: Tuple[int, int, int, int],
    new_archive: Optional[str] = None,
    old_fw_tar: Optional[str],
    platform: str,
    projectname: str,
    release: str,
    run_dir: str,
) -> str:
    """Previous release whose firmware version is strictly older than new_ver.

    Walk older packages by release date and read the version from the package.
    A dotted version in one filename must not hide a nearer previous package
    whose name is date-only.
    """
    if old_fw_tar:
        path = os.path.abspath(str(old_fw_tar))
        if not os.path.isfile(path):
            raise FileNotFoundError("old_fw_tar not found: %s" % path)
        return path

    listed = list_svn_archives(logger, platform, projectname, release)
    if not listed:
        raise RuntimeError("svn has no archives to pick an older version from")

    new_base = os.path.basename(new_archive or "")
    new_stamp = parse_release_stamp(new_base)
    new_name = os.path.basename(new_base) if new_base else ""

    def _probe_order(rel: str):
        base = os.path.basename(rel)
        stamp = parse_release_stamp(base) or 0
        return (stamp, base.lower())

    candidates = []
    for rel in listed:
        base = os.path.basename(rel)
        if new_name and base == new_name:
            continue
        stamp = parse_release_stamp(base)
        if new_stamp and stamp and stamp >= new_stamp:
            continue
        candidates.append(rel)
    if not candidates:
        # No date filter matched — still try everything except the new archive.
        candidates = [
            rel for rel in listed
            if not (new_name and os.path.basename(rel) == new_name)
        ]
    # Previous release first. Stop at the first package whose version is older.
    candidates = sorted(candidates, key=_probe_order, reverse=True)
    logger.info(
        "[inband] probing previous svn archive(s) for version < %s: %s",
        version_str(new_ver), len(candidates),
    )
    probe_root = os.path.join(run_dir, "svn_old_probe")
    os.makedirs(probe_root, exist_ok=True)
    for rel in candidates:
        stem = os.path.basename(rel)
        dest = os.path.join(probe_root, stem)
        try:
            _svn_export_archive(logger, rel, dest)
            _fw_bin, ver_s, ver = prepare_inband_package(
                logger, dest, run_dir=probe_root, label="probe_%s" % stem,
                release=release,
            )
        except Exception as e:
            logger.warning("[inband] probe skip %s: %s", rel, e)
            continue
        if ver < new_ver:
            logger.info(
                "[inband] previous package %s ver=%s < new=%s",
                rel, ver_s, version_str(new_ver),
            )
            return dest
        logger.info(
            "[inband] skip %s ver=%s; not older than %s",
            rel, ver_s, version_str(new_ver),
        )
    raise RuntimeError(
        "no svn package older than %s (platform=%s project=%s release=%s). "
        "Pass --old-fw-tar explicitly if needed."
        % (version_str(new_ver), platform, projectname, release)
    )


def _diag_cmd(diag_home_or_bin: str, index: int, *parts: str) -> str:
    path = str(diag_home_or_bin or "").rstrip("/")
    args = " ".join(shlex.quote(str(p)) for p in parts)
    if path.endswith("/diagnostics") or os.path.basename(path) == "diagnostics":
        return "%s -i %s %s" % (shlex.quote(path), int(index), args)
    return "cd %s && ./diagnostics -i %s %s" % (
        shlex.quote(path), int(index), args,
    )


def _md5_file_short(path: str, n: int = 8) -> str:
    digest = hashlib.md5()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()[: max(4, int(n))]


def remote_fw_upload_name(local_bin: str) -> str:
    """``fw_image.bin`` + content → ``fw_image_<md5>.bin``，同名不同内容可区分。"""
    base = os.path.basename(str(local_bin) or "fw.bin")
    stem, ext = os.path.splitext(base)
    if not ext:
        ext = ".bin"
    try:
        digest = _md5_file_short(local_bin)
    except OSError:
        digest = "unknown"
    return "%s_%s%s" % (stem or "fw", digest, ext)


def _upload_fw_to_dut(
    logger, host, username, password, local_bin: str, remote_dir: str,
    *,
    remote_name: Optional[str] = None,
) -> str:
    """Upload local bin; default remote name is ``basename_md5.bin`` (no clash)."""
    name = str(remote_name or "").strip() or remote_fw_upload_name(local_bin)
    remote = "%s/%s" % (remote_dir.rstrip("/"), name)
    rc = remotecp(
        local_bin, remote, logger, action="put",
        ip=host, username=username, password=password,
    )
    if rc != 0:
        raise RuntimeError("upload fw image failed: %s -> %s rc=%s" % (local_bin, remote, rc))
    logger.info("[inband] uploaded %s -> %s", local_bin, remote)
    return remote


def inband_dl_and_toggle(
    logger,
    host,
    username,
    password,
    *,
    diag_bin: str,
    indices: Sequence[int],
    remote_fw: str,
    flash_timeout: int,
    remote_fw_by_index: Optional[dict] = None,
) -> None:
    """``dl fw`` then ``toggle fw`` on each switch index.

    ``remote_fw`` is the shared image; ``remote_fw_by_index`` may override per Index.
    """
    timeout = max(300, int(flash_timeout or 1800))
    by_idx = remote_fw_by_index or {}
    for idx in indices:
        img = by_idx.get(int(idx), remote_fw)
        logger.info("[inband] dl fw index=%s image=%s", idx, img)
        rc = remotecmd(
            _diag_cmd(diag_bin, idx, "dl", "fw", img),
            logger, host, username, password,
            timeout=timeout, cmd_timeout=timeout,
        )
        if rc != 0:
            raise RuntimeError("dl fw failed index=%s rc=%s" % (idx, rc))
        logger.info("[inband] toggle fw index=%s", idx)
        rc = remotecmd(
            _diag_cmd(diag_bin, idx, "toggle", "fw"),
            logger, host, username, password,
            timeout=max(120, min(600, timeout // 3)),
            cmd_timeout=max(120, min(600, timeout // 3)),
        )
        if rc != 0:
            raise RuntimeError("toggle fw failed index=%s rc=%s" % (idx, rc))


def _reboot_wait(
    logger, host, username, password,
    *, bmc_ip, bmc_user, bmc_pass,
    ssh_timeout, cmd_timeout, wait_os_timeout, post_wait,
    label: str,
) -> None:
    from stress.reboottest.remote_checks import reboot_and_wait_os

    logger.info("[inband] reboot (%s)", label)
    reboot_and_wait_os(
        logger, host, username, password,
        timeout=int(wait_os_timeout or 900),
        ssh_timeout=int(ssh_timeout or 120),
        cmd_timeout=int(cmd_timeout or 40),
        post_wait=int(post_wait if post_wait is not None else 90),
        bmc_ip=bmc_ip, bmc_user=bmc_user, bmc_pass=bmc_pass,
        after_flash=True,
    )


def _check_versions(
    logger, host, username, password,
    *, indices: Sequence[int], expect_ver: str, diag_bin: str, local_fw: str,
    release: str = "release", expected_sid_by_index=None,
) -> None:
    from flash_fw.flashfw_main import check_fw_version

    sid_by_index = expected_sid_by_index or {}
    for idx in indices:
        ok = check_fw_version(
            logger, host, username, password, local_fw,
            release=release or "release", index=int(idx), diag_bin=diag_bin,
            expected_sid=sid_by_index.get(int(idx)),
        )
        if not ok:
            raise RuntimeError(
                "version check failed index=%s expect~=%s" % (idx, expect_ver)
            )
        logger.info(
            "inband version check index=%s expect=%s --------------------------------------- [Pass]",
            idx, expect_ver,
        )


def flash_inband_round(
    logger, host, username, password,
    *,
    local_fw: str,
    expect_ver: str,
    diag_bin: str,
    remote_dir: str,
    indices: Sequence[int],
    flash_timeout: int,
    bmc_ip=None, bmc_user=None, bmc_pass=None,
    ssh_timeout=120, cmd_timeout=40, wait_os_timeout=900, post_wait=90,
    local_fw_by_index: Optional[dict] = None,
    release: str = "release",
    expected_sid_by_index=None,
) -> None:
    """dl+toggle → reboot → check → reboot again.

    ``local_fw`` is the shared image (from ``--fw-tar``). Optional
    ``local_fw_by_index`` (Index → local path) overrides per switch
    (``--fw-image-path1`` → Index 0, path2 → Index 1, …).
    """
    by_local = {int(k): v for k, v in (local_fw_by_index or {}).items() if v}
    # Cache by abspath: same file / same md5 → one remote object.
    uploaded = {}  # type: dict
    remote_fw = _upload_fw_to_dut(
        logger, host, username, password, local_fw, remote_dir,
    )
    uploaded[os.path.abspath(local_fw)] = remote_fw
    remote_by_idx = {}
    for idx, loc in by_local.items():
        ap = os.path.abspath(loc)
        if ap in uploaded:
            remote_by_idx[int(idx)] = uploaded[ap]
            continue
        remote = _upload_fw_to_dut(
            logger, host, username, password, loc, remote_dir,
        )
        uploaded[ap] = remote
        remote_by_idx[int(idx)] = remote
        logger.info(
            "[inband] per-switch image index=%s ← %s (%s)",
            idx, loc, os.path.basename(remote),
        )
    inband_dl_and_toggle(
        logger, host, username, password,
        diag_bin=diag_bin, indices=indices, remote_fw=remote_fw,
        flash_timeout=flash_timeout,
        remote_fw_by_index=remote_by_idx or None,
    )
    _reboot_wait(
        logger, host, username, password,
        bmc_ip=bmc_ip, bmc_user=bmc_user, bmc_pass=bmc_pass,
        ssh_timeout=ssh_timeout, cmd_timeout=cmd_timeout,
        wait_os_timeout=wait_os_timeout, post_wait=post_wait,
        label="after toggle",
    )
    for idx in indices:
        loc = by_local.get(int(idx), local_fw)
        _check_versions(
            logger, host, username, password,
            indices=[idx], expect_ver=expect_ver, diag_bin=diag_bin, local_fw=loc,
            release=release, expected_sid_by_index=expected_sid_by_index,
        )
    _reboot_wait(
        logger, host, username, password,
        bmc_ip=bmc_ip, bmc_user=bmc_user, bmc_pass=bmc_pass,
        ssh_timeout=ssh_timeout, cmd_timeout=cmd_timeout,
        wait_os_timeout=wait_os_timeout, post_wait=post_wait,
        label="after version check",
    )


def _same_switch_id(left, right):
    try:
        return int(left) == int(right)
    except (TypeError, ValueError):
        return str(left).strip() == str(right).strip()


def _switch_indices(logger, host, username, password, diag_bin: str, cmd_timeout: int):
    from stress.reboottest.runner import collect_switch_inventory

    rows = collect_switch_inventory(
        logger, host, username, password, diag_bin,
        cmd_timeout=max(90, int(cmd_timeout or 40)),
        retries=20, retry_delay=8, require_rows=True,
        prefer_snapshot=False,
    )
    indices = []
    sid_by_index = {}
    for r in rows or []:
        try:
            idx = int(r.get("index"))
        except (TypeError, ValueError):
            continue
        indices.append(idx)
        if r.get("switch_id") is not None and str(r.get("switch_id")).strip() != "":
            sid_by_index[idx] = r.get("switch_id")
    if not indices:
        raise RuntimeError("diagnostics --list returned no switch index")
    indices = sorted(set(indices))
    logger.info("[inband] switch indices=%s", indices)
    return indices, sid_by_index


def _resolve_per_switch_bins(
    logger,
    *,
    run_dir: str,
    fw_image_paths: Sequence[Optional[str]],
    shared_fw: Optional[str],
    shared_ver: Optional[Tuple[int, int, int, int]],
    label: str,
    release: str = "release",
) -> Tuple[Optional[str], Optional[str], Optional[Tuple[int, int, int, int]], dict]:
    """Build Index→local bin from ``--fw-image-path1..4`` (pathN → Index N-1).

    Returns ``(shared_fw, ver_s, ver, by_index)``. If only per-path images are
    given (no ``--fw-tar``), the first resolved path becomes the shared fallback.
    """
    by_index = {}
    first = None
    first_ver_s = None
    first_ver = None
    for i, raw in enumerate(fw_image_paths or []):
        p = str(raw or "").strip()
        if not p:
            continue
        fw_bin, ver_s, ver = prepare_inband_path(
            logger, p, run_dir=run_dir, label="%s_sw%s" % (label, i),
            release=release,
        )
        by_index[i] = fw_bin
        if first is None:
            first, first_ver_s, first_ver = fw_bin, ver_s, ver
        logger.info(
            "[inband] fw-image-path%s → Index %s image=%s ver=%s",
            i + 1, i, fw_bin, ver_s,
        )
    if shared_fw:
        return shared_fw, version_str(shared_ver), shared_ver, by_index
    if first is None:
        return None, None, None, {}
    return first, first_ver_s, first_ver, by_index


def flashfw_inband_main(
    logger, host, username, password,
    *,
    mode: str = "once",
    cycles: int = 5,
    fw_tar=None,
    old_fw_tar=None,
    fw_image_path1=None,
    fw_image_path2=None,
    fw_image_path3=None,
    fw_image_path4=None,
    git_or_svn="svn",
    platform="yunxi",
    projectname="yunduv",
    cfg="cfg1",
    release="release",
    config="comm/config/lab_config.yaml",
    tool=None,
    flash_timeout=1800,
    bmc_ip=None, bmc_user=None, bmc_pass=None,
    ssh_timeout=120, cmd_timeout=40, wait_os_timeout=900, post_wait=90,
) -> bool:
    """SERVER_SYS_FUN_010 (once) / SERVER_SYS_FUN_011 (cycle)."""
    from flash_fw import flashfw_main as ff
    from stress.reboottest.runner import prepare_host_support_files
    from stress.reboottest.remote_checks import resolve_diag_bin
    from comm.config_loader import resolve_diagnostics_zip

    ff.load_config(config)
    mode = str(mode or "once").strip().lower()
    if mode not in ("once", "cycle"):
        raise ValueError("mode must be once|cycle, got %r" % mode)
    cycles = max(1, int(cycles or 5))

    _rid, run_dir = ff._fw_local_run_dir()
    logger.info("[inband] mode=%s cycles=%s run_dir=%s", mode, cycles, run_dir)

    lab_tool = str(getattr(ff, "diagnostics_tools", "") or "").strip()
    effective_tool = str(tool or lab_tool or "").strip()
    diag_bin = None
    support_pkg = effective_tool
    if effective_tool.startswith("/") and effective_tool.rstrip("/").endswith("diagnostics"):
        diag_bin = effective_tool
        support_pkg = lab_tool or "diagnostics"
    pkg, zip_path = resolve_diagnostics_zip(name=support_pkg)
    pkg = prepare_host_support_files(
        logger, host, username, password, pkg, diag_zip=zip_path,
    )
    if diag_bin is None:
        diag_bin = resolve_diag_bin(pkg) or ("/home/%s/diagnostics" % pkg)
    diag_bin = resolve_diag_bin(diag_bin) or diag_bin
    remote_dir = os.path.dirname(str(diag_bin).rstrip("/")) or ("/home/%s" % pkg)

    path_args = (fw_image_path1, fw_image_path2, fw_image_path3, fw_image_path4)
    has_paths = any(str(p or "").strip() for p in path_args)
    from flash_fw.flashfw_main import normalize_release, resolve_user_flash_release
    local_inputs = [p for p in (fw_tar, old_fw_tar, *path_args) if str(p or "").strip()]
    # 本地包未指定 --release 时保留 None，解压时按文件名判定 MD5。
    # 从 SVN 拉包时省略 --release 仍走 release 目录。
    svn_release = normalize_release(release)
    if not svn_release:
        svn_release = resolve_user_flash_release(None, local_inputs) if local_inputs else "release"

    new_fw = new_ver_s = new_ver = None
    new_by_index = {}
    new_archive = None
    if fw_tar or not has_paths:
        new_archive = resolve_new_archive(
            logger,
            fw_tar=fw_tar,
            git_or_svn=git_or_svn,
            platform=platform,
            projectname=projectname,
            release=svn_release,
            run_dir=run_dir,
        )
        new_fw, new_ver_s, new_ver = prepare_inband_package(
            logger, new_archive, run_dir=run_dir, label="new", release=release,
        )

    new_fw, new_ver_s, new_ver, new_by_index = _resolve_per_switch_bins(
        logger,
        run_dir=run_dir,
        fw_image_paths=path_args,
        shared_fw=new_fw,
        shared_ver=new_ver,
        label="new",
        release=release,
    )
    if not new_fw or not new_ver:
        raise RuntimeError(
            "in-band needs --fw-tar (.bin/.tar.gz) and/or --fw-image-path1.."
        )

    old_fw = old_ver_s = None
    if mode == "cycle":
        old_archive = resolve_old_archive(
            logger,
            new_ver=new_ver,
            new_archive=new_archive or new_fw,
            old_fw_tar=old_fw_tar,
            platform=platform,
            projectname=projectname,
            release=svn_release,
            run_dir=run_dir,
        )
        old_fw, old_ver_s, old_ver = prepare_inband_package(
            logger, old_archive, run_dir=run_dir, label="old", release=release,
        )
        if not (old_ver < new_ver):
            raise RuntimeError(
                "old version %s is not older than new %s"
                % (old_ver_s, new_ver_s)
            )

    indices, sid_by_index = _switch_indices(
        logger, host, username, password, diag_bin, cmd_timeout,
    )

    def _round(local_fw, ver_s, tag, by_index=None):
        nonlocal indices, sid_by_index
        logger.info("==== inband round %s expect=%s ====", tag, ver_s)
        live_indices, live_sids = _switch_indices(
            logger, host, username, password, diag_bin, cmd_timeout,
        )
        if list(live_indices) != list(indices):
            raise RuntimeError(
                "inband switch index changed: was %s now %s" % (indices, live_indices)
            )
        for idx in indices:
            was = sid_by_index.get(int(idx))
            now = live_sids.get(int(idx))
            if was is not None and now is not None and not _same_switch_id(was, now):
                raise RuntimeError(
                    "inband index %s Switch ID changed: was %s now %s"
                    % (idx, was, now)
                )
        sid_by_index = live_sids or sid_by_index
        flash_inband_round(
            logger, host, username, password,
            local_fw=local_fw, expect_ver=ver_s,
            diag_bin=diag_bin,
            remote_dir=remote_dir, indices=indices,
            flash_timeout=flash_timeout,
            bmc_ip=bmc_ip, bmc_user=bmc_user, bmc_pass=bmc_pass,
            ssh_timeout=ssh_timeout, cmd_timeout=cmd_timeout,
            wait_os_timeout=wait_os_timeout, post_wait=post_wait,
            local_fw_by_index=by_index or None,
            release=svn_release,
            expected_sid_by_index=sid_by_index,
        )
        _live_indices, sid_by_index = _switch_indices(
            logger, host, username, password, diag_bin, cmd_timeout,
        )
        logger.info(
            "inband round %s expect=%s --------------------------------------- [Pass]",
            tag, ver_s,
        )

    try:
        if mode == "once":
            _round(new_fw, new_ver_s, "new", by_index=new_by_index)
        else:
            # Start with older version (刷回低版本), then alternate; always finish on new.
            if new_by_index:
                logger.info(
                    "[inband] cycle old rounds use the shared old image; "
                    "new rounds keep per-switch --fw-image-pathN"
                )
            for i in range(cycles):
                if i % 2 == 0:
                    _round(old_fw, old_ver_s, "cycle%s-old" % (i + 1))
                else:
                    _round(
                        new_fw, new_ver_s, "cycle%s-new" % (i + 1),
                        by_index=new_by_index,
                    )
            logger.info("[inband] ensure final version is new=%s", new_ver_s)
            _round(new_fw, new_ver_s, "final-new", by_index=new_by_index)
    except Exception as e:
        logger.error("[inband] failed: %s", e)
        # A recover flash rewrites version and UART state, so the failed
        # round can no longer be inspected. Leave the DUT as the failure left it.
        logger.error("[inband] keep DUT state after failure; skip recover flash")
        return False
    logger.info("[inband] done; DUT left on %s", new_ver_s)
    return True
