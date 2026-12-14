import hashlib
import os
import sys
import re
import shlex
import datetime
from multiprocessing import Process, Queue
_comm_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _comm_dir not in sys.path:
    sys.path.insert(0, _comm_dir)

from comm.ssh_ops import remotecmd, callcmd, remotecp
from comm.logger import setup_logger, get_log_dir
from comm.paths import (
    get_build_dir, get_logs_dir, get_fw_run_dir, get_fw_latest_dir, ensure_dir,
)
# from comm.ssh import ssh_client
import shutil
import time
import uuid
import yaml
import argparse

BUILD_DIR = get_build_dir()

# SSH session budget for compile-host clone/build/pack (fw builds >> default 120s).
DEFAULT_COMPILE_CMD_TIMEOUT = 1800  # 30 min; fw builds exceed default remotecmd 120s
compile_cmd_timeout = DEFAULT_COMPILE_CMD_TIMEOUT


def _build_path(*parts):
    return os.path.join(BUILD_DIR, *parts)


def _compile_timeout():
    """Effective compile SSH timeout: env > config/global > default."""
    env = os.environ.get("REBOOT_COMPILE_TIMEOUT", "").strip()
    if env.isdigit():
        return max(60, int(env))
    try:
        return max(60, int(compile_cmd_timeout or DEFAULT_COMPILE_CMD_TIMEOUT))
    except (TypeError, ValueError):
        return DEFAULT_COMPILE_CMD_TIMEOUT


def _compile_remotecmd(cmd, logger):
    """remotecmd on compile host with long cmd_timeout, short connect."""
    t = _compile_timeout()
    return remotecmd(
        cmd, logger, compile_ip, compile_username, compile_password,
        timeout=t, connect_timeout=60, cmd_timeout=t,
    )


def _make_fw_run_id():
    """Unique id for compile/extract isolation (timestamp + pid + short uuid)."""
    return "%s_%s_%s" % (
        datetime.datetime.now().strftime("%Y%m%d_%H%M%S"),
        os.getpid(),
        uuid.uuid4().hex[:8],
    )


def _fw_local_run_dir(run_id=None):
    """Local per-run dir: artifacts/build/runs/<run_id>/."""
    rid = run_id or _make_fw_run_id()
    return rid, get_fw_run_dir(rid)


def _set_fw_latest(run_id):
    """Point artifacts/build/latest → runs/<run_id> for svn/git fallback."""
    latest = get_fw_latest_dir()
    target = get_fw_run_dir(run_id)
    try:
        if os.path.islink(latest) or os.path.isfile(latest):
            os.remove(latest)
        elif os.path.isdir(latest) and not os.path.islink(latest):
            shutil.rmtree(latest)
        os.symlink(target, latest)
    except OSError:
        # Fallback: materialize latest/ if symlink not allowed.
        ensure_dir(latest)
        with open(os.path.join(latest, "RUN_ID"), "w") as f:
            f.write(str(run_id))
        src_tar = os.path.join(target, "output.tar.gz")
        dst_tar = os.path.join(latest, "output.tar.gz")
        if os.path.isfile(src_tar):
            shutil.copy2(src_tar, dst_tar)
        return latest
    return latest


def _latest_output_tar():
    """Resolve last successful output.tar.gz (latest symlink, else legacy path)."""
    latest = get_fw_latest_dir()
    candidates = [
        os.path.join(latest, "output.tar.gz"),
        _build_path("output.tar.gz"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    # Newest under runs/*/output.tar.gz
    runs_root = os.path.join(BUILD_DIR, "runs")
    if os.path.isdir(runs_root):
        found = []
        for name in os.listdir(runs_root):
            tar = os.path.join(runs_root, name, "output.tar.gz")
            if os.path.isfile(tar):
                found.append(tar)
        if found:
            found.sort(key=lambda p: os.path.getmtime(p), reverse=True)
            return found[0]
    return None


def _run_dir(logger):
    """Per-run log folder (like reboottest); fallback to build dir."""
    try:
        d = get_log_dir(logger)
        if d:
            return d
    except Exception:
        pass
    return BUILD_DIR


def _run_path(logger, *parts):
    """Write run-scoped artifacts under this execution's log directory."""
    base = _run_dir(logger)
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, *parts)


def load_config(config):
    with open(config, 'r') as f:
        config = yaml.safe_load(f)
        global compile_username, compile_password, compile_ip, git_ip, git_user, svn_url, diagnostics_tools
        global compile_cmd_timeout
        compile_username = config['compile_username']
        compile_password = config['compile_password']
        compile_ip = config['compile_ip']
        git_ip = config['git_ip']
        git_user = config['git_user']
        # git_url = config['git_url']
        svn_url = config['svn_url']
        diagnostics_tools = config['diagnostics_tools']
        raw_to = config.get("compile_cmd_timeout", DEFAULT_COMPILE_CMD_TIMEOUT)
        try:
            compile_cmd_timeout = max(60, int(raw_to))
        except (TypeError, ValueError):
            compile_cmd_timeout = DEFAULT_COMPILE_CMD_TIMEOUT


def _fw_ctx(platform, projectname, release_type='release', run_id=None):
    """Load product catalog entry + common template kwargs.

    When run_id is set, work_dir becomes ``{base}__{run_id}`` on the compile
    host so concurrent jobs never share clone/build/pack trees.
    """
    from comm.config_loader import get_fw_product, format_fw_template
    product = get_fw_product(platform=platform, projectname=projectname, release=release_type)
    git_url = "ssh://%s@%s:29418/" % (git_user, git_ip)
    base_wd = product["git"]["work_dir"] or product["git"]["repo"] or "yundu"
    if run_id:
        work_dir = "%s__%s" % (base_wd, run_id)
    else:
        work_dir = base_wd
    kw = dict(
        git_url=git_url,
        svn_url=svn_url,
        platform=product["platform"],
        projectname=product["projectname"],
        release=release_type,
        release_type=release_type,
        repo=product["git"]["repo"],
        work_dir=work_dir,
        run_id=run_id or "",
    )
    svn_path = format_fw_template(product["svn"]["path"], **kw)
    kw["svn_path"] = svn_path
    kw["path_filter"] = format_fw_template(product["svn"]["path_filter"], **kw)
    return product, kw, format_fw_template


def _cleanup_remote_work_dir(logger, work_dir):
    """Best-effort remove isolated compile-host tree after fetch."""
    if not work_dir:
        return
    # work_dir is always repo__run_id (safe charset); still quote for ssh.
    cmd = "rm -rf -- %s" % shlex.quote(work_dir)
    try:
        # Cleanup can use shorter budget than full build.
        ret = remotecmd(
            cmd, logger, compile_ip, compile_username, compile_password,
            timeout=600, connect_timeout=60, cmd_timeout=600,
        )
        if ret == 0:
            logger.info("[fw-git] cleaned remote work_dir=%s", work_dir)
        else:
            logger.warning("[fw-git] cleanup remote work_dir=%s rc=%s", work_dir, ret)
    except Exception as e:
        logger.warning("[fw-git] cleanup remote work_dir=%s failed: %s", work_dir, e)


def normalize_fw_branch(branch):
    """User passes short name; map to remotes/origin/<name>.

    Accepts ``master``, ``origin/master``, ``remotes/origin/master`` → short ``master``.
    Empty / None → ``master``.
    """
    name = str(branch or "").strip()
    if not name:
        return "master"
    # Strip common prefixes so callers only need the leaf branch name.
    for prefix in ("refs/remotes/origin/", "remotes/origin/", "origin/"):
        if name.startswith(prefix):
            name = name[len(prefix):]
            break
    name = name.strip().lstrip("/")
    if not name or "/" in name or name in (".", ".."):
        raise ValueError(
            "invalid --fw-branch %r (pass short name only, e.g. master / xxxxx)" % (branch,)
        )
    return name


def checkout_fw_branch(logger, work_dir, branch="master"):
    """After clone: fetch + force checkout remotes/origin/<branch>, prove HEAD matches.

    Compile host login shell may be sh/csh — always wrap with one-line
    ``bash -c "..."`` (same style as clone_cmd / build_cmd).

    Note: ``./build-platform.sh <platform> ...`` first arg is --platform, NOT git branch.
    """
    short = normalize_fw_branch(branch)
    remote_ref = "remotes/origin/%s" % short
    wd = str(work_dir)
    logger.info("[fw-git] checkout branch=%s (ref=%s) in %s", short, remote_ref, wd)

    # Single bash -c: fetch tip → force checkout → prove branch name + commit.
    # Avoid $(...) entirely — login shell may be sh/csh and expand it before bash runs.
    prove_cmd = (
        'bash -c "'
        "cd %s && "
        "git fetch origin %s:refs/remotes/origin/%s && "
        "git checkout -f -B %s refs/remotes/origin/%s && "
        "git rev-parse HEAD > .fw_git_head && "
        "git rev-parse refs/remotes/origin/%s > .fw_git_tip && "
        "git rev-parse --abbrev-ref HEAD > .fw_git_br && "
        "echo -n '[fw-git] proven_branch=' && cat .fw_git_br && "
        "echo -n '[fw-git] proven_commit=' && git rev-parse --short HEAD && "
        "git log -1 --oneline && "
        "diff -q .fw_git_head .fw_git_tip >/dev/null && "
        "grep -qx %s .fw_git_br"
        '"'
    ) % (wd, short, short, short, short, short, short)
    ret = _compile_remotecmd(prove_cmd, logger)
    if ret != 0:
        list_cmd = 'bash -c "cd %s && git branch -r 2>/dev/null | head -n 40"' % wd
        _compile_remotecmd(list_cmd, logger)
        status_cmd = (
            'bash -c "cd %s && git status -sb; '
            'echo -n HEAD_BRANCH=; git rev-parse --abbrev-ref HEAD; '
            'echo -n HEAD_COMMIT=; git rev-parse --short HEAD; '
            'echo -n ORIGIN_TIP=; git rev-parse --short refs/remotes/origin/%s 2>/dev/null || echo missing"'
        ) % (wd, short)
        _compile_remotecmd(status_cmd, logger)
        logger.error(
            "[fw-git] branch switch NOT proven for %s (expected %s, HEAD must match); "
            "abort before compile",
            short, remote_ref,
        )
        return False
    logger.info("[fw-git] branch switch proven: HEAD == %s", remote_ref)
    return True


def download_fw_source(platform, projectname, logger=None, release_type='release', run_id=None, branch="master"):
    """Clone git repo into isolated work_dir on compile host, then checkout branch."""
    product, kw, fmt = _fw_ctx(platform, projectname, release_type=release_type, run_id=run_id)
    repo = product["git"]["repo"]
    logger.info(
        "Download fw source (repo=%s work_dir=%s) platform=%s project=%s branch=%s",
        repo, kw["work_dir"], product["platform"], product["projectname"],
        normalize_fw_branch(branch),
    )
    command = fmt(product["git"]["clone_cmd"], **kw)
    if not command:
        raise RuntimeError("git.clone_cmd missing for %s/%s" % (platform, projectname))
    logger.info("[fw-git] clone timeout=%ss", _compile_timeout())
    ret = _compile_remotecmd(command, logger)
    if ret != 0:
        logger.error("Download repo %s -> %s failed.", repo, kw["work_dir"])
        return False
    logger.info("Download repo %s -> %s succeed.", repo, kw["work_dir"])
    if not checkout_fw_branch(logger, kw["work_dir"], branch=branch):
        return False
    return True


def build_fw_source(platform, projectname, logger, release_type='release', run_id=None):
    """Build firmware on compile host (build_cmd from fw_products.yaml)."""
    product, kw, fmt = _fw_ctx(platform, projectname, release_type=release_type, run_id=run_id)
    logger.info(
        "Build fw platform=%s project=%s release=%s work_dir=%s timeout=%ss",
        product["platform"], product["projectname"], release_type, kw["work_dir"],
        _compile_timeout(),
    )
    command = fmt(product["git"]["build_cmd"], **kw)
    if not command:
        raise RuntimeError("git.build_cmd missing for %s/%s" % (platform, projectname))
    logger.info("[fw-git] build: %s", command)
    ret = _compile_remotecmd(command, logger)
    if ret != 0:
        logger.error("Build %s/%s failed.", product["platform"], product["projectname"])
        return False
    logger.info("Build %s/%s succeed.", product["platform"], product["projectname"])
    return True


def get_fw_image_from_compile(projectname, platform, logger, release_type='release', branch="master"):
    """Clone + checkout branch + build + pack on compile host; fetch to local run dir."""
    run_id, run_dir = _fw_local_run_dir()
    product, kw, fmt = _fw_ctx(platform, projectname, release_type=release_type, run_id=run_id)
    work_dir = kw["work_dir"]
    try:
        branch_name = normalize_fw_branch(branch)
    except ValueError as e:
        logger.error("[fw-git] %s", e)
        return None
    logger.info(
        "[fw-git] run_id=%s remote_work_dir=%s local=%s compile_timeout=%ss branch=%s",
        run_id, work_dir, run_dir, _compile_timeout(), branch_name,
    )
    try:
        if not download_fw_source(
            platform, projectname, logger, release_type=release_type, run_id=run_id,
            branch=branch_name,
        ):
            return None
        if not build_fw_source(
            platform, projectname, logger, release_type=release_type, run_id=run_id,
        ):
            return None
        pack_cmd = fmt(product["git"]["pack_cmd"], **kw)
        remote_tar = fmt(product["git"]["remote_tar"], **kw)
        if not pack_cmd or not remote_tar:
            raise RuntimeError("git.pack_cmd/remote_tar missing for %s/%s" % (platform, projectname))
        logger.info("[fw-git] pack: %s", pack_cmd)
        ret = _compile_remotecmd(pack_cmd, logger)
        if ret != 0:
            raise Exception("Pack firmware image failed for %s/%s" % (platform, projectname))
        logger.info("Get project %s/%s firmware image.", product["platform"], product["projectname"])
        local_tar = os.path.join(run_dir, "output.tar.gz")
        # Large firmware tars; default remotecp 60s is often too short.
        fetch_to = max(600, min(_compile_timeout(), 3600))
        ret = remotecp(
            local_tar, remote_tar, logger, action="get",
            ip=compile_ip, username=compile_username, password=compile_password,
            timeout=fetch_to,
        )
        if ret != 0:
            raise Exception("Fetch firmware image failed for %s/%s" % (platform, projectname))
        _set_fw_latest(run_id)
        logger.info("[fw-git] local tar ready: %s", local_tar)
        return local_tar
    finally:
        _cleanup_remote_work_dir(logger, work_dir)


def check_svn_update(logger, projectname='yunduv', platform='yunxi', release='release'):
    """Check svn updates under product-specific path from fw_products.yaml."""
    product, kw, fmt = _fw_ctx(platform, projectname, release_type=release)
    svn_path = kw["svn_path"]
    path_filter = kw["path_filter"]
    log_limit = int(product["svn"]["log_limit"] or 3)
    full_url = "%s%s" % (svn_url, svn_path.lstrip("/"))
    command = "svn log -l %s -v %s" % (log_limit, full_url)
    logger.info("[fw-svn] platform=%s project=%s path=%s", product["platform"], product["projectname"], full_url)
    ret, msg = callcmd(logger, command)
    if not ret:
        logger.error("Get svn log failed: %s", full_url)
        return False, []
    logger.info("Get svn log succeed.")
    update_files = [
        i.strip().split()[-1]
        for i in msg.split("\n")
        if i.strip().startswith("A") and path_filter in i.strip()
    ]
    if not update_files:
        logger.error("Check svn update failed. No new file updated under %s", full_url)
        update_files = []
    logger.info("Check svn update succeed. New file updated: %s", update_files)
    return True, update_files

def get_fw_image_from_svn(update_files, logger, ip, username, password, projectname='', platform='', cfg='', release='debug'):
    """Fetch svn firmware into an isolated local run dir, then upload to DUT."""
    run_id, run_dir = _fw_local_run_dir()
    svn_dir = ensure_dir(os.path.join(run_dir, "svn"))
    extract_dir = os.path.join(run_dir, "output")
    logger.info("[fw-svn] run_id=%s local=%s", run_id, run_dir)
    print(f"Check svn update files: {update_files}")
    all_image_list = []
    for i in update_files:
        # 过滤fpga和emu版本
        if (release not in i) or (projectname not in i) or ('fpga' in i) or ('emu' in i):
            continue

        archive_name = os.path.basename(i)
        local_archive = os.path.join(svn_dir, archive_name)
        ret, msg = callcmd(
            logger,
            "rm -rf %s; svn export %s%s %s" % (
                shlex.quote(local_archive), svn_url, i, shlex.quote(local_archive),
            ),
        )
        if not ret:
            raise Exception(f"Get svn file {i} failed.")

        ret, msg = callcmd(
            logger,
            "rm -rf %s; mkdir -p %s" % (shlex.quote(extract_dir), shlex.quote(extract_dir)),
        )
        if i.endswith('.zip'):
            ret, msg = callcmd(
                logger,
                "unzip -oq %s -d %s" % (shlex.quote(local_archive), shlex.quote(extract_dir)),
            )
        elif i.endswith('.tar.gz') or i.endswith('.tgz') or i.endswith('.tar'):
            ret, msg = callcmd(
                logger,
                "tar xf %s -C %s" % (shlex.quote(local_archive), shlex.quote(extract_dir)),
            )
        if not ret:
            raise Exception(f'Unzip file {archive_name} failed.')

        verify_fw_md5(logger, extract_dir, required=True)
        all_image_list = _select_fw_images(logger, get_all_image(extract_dir), cfg=cfg)
        #删除残留文件
        ret = remotecmd(f"rm -rf /home/{diagnostics_tools}/*.bin", logger, ip, username, password)
        if ret != 0:
            raise Exception("Delete residual files failed.")
        else:
            logger.info("Delete residual files succeed.")
        # 上传固件镜像文件到目标设备
        for file in all_image_list:
            remote_name = "%s__%s" % (
                os.path.basename(os.path.dirname(os.path.abspath(file))) or "img",
                os.path.basename(file),
            )
            ret = remotecp(
                file, f"/home/{diagnostics_tools}/{remote_name}", logger,
                action="put", ip=ip, username=username, password=password,
            )
            if ret != 0:
                raise Exception(f"Upload firmware image {os.path.basename(file)} to target device failed.")
            else:
                logger.info(f"Upload firmware image {os.path.basename(file)} to target device succeed.")

    if all_image_list:
        # Pack extract for fallback reuse (latest → this run).
        packed = os.path.join(run_dir, "output.tar.gz")
        if not os.path.isfile(packed) and os.path.isdir(extract_dir):
            callcmd(
                logger,
                "tar czf %s -C %s ." % (shlex.quote(packed), shlex.quote(extract_dir)),
            )
        _set_fw_latest(run_id)

    return sorted([
        f'/home/{diagnostics_tools}/{os.path.basename(os.path.dirname(os.path.abspath(i))) or "img"}__{os.path.basename(i)}'
        for i in all_image_list
    ])

def get_all_image(dirpath='output'):
    all_image_list = []
    for dir, _, filename in os.walk(dirpath):
        if isinstance(filename, list):
            for file in filename:
                if 'all_image' in file and file.endswith('.bin') and 'encrypt' not in file:
                    all_image_list.append(os.path.join(dir, file))
        else:
            if 'all_image' in filename and filename.endswith('.bin') and 'encrypt' not in filename:
                all_image_list.append(os.path.join(dir, file))
    return all_image_list


# Match cfgN in path or filename (new: .../cfg1_xxx/...; old: all_image_sw0_cfg2.bin).
# N is unbounded so future products can have cfg3+.
_CFG_TOKEN_RE = re.compile(r"(?:^|[/_\-])cfg(\d+)(?:[/_\-]|$)", re.I)


def _normalize_cfg(cfg, default="cfg1"):
    """Accept cfgN or bare digits (e.g. 1 → cfg1); default cfg1."""
    text = str(cfg or default).strip().lower()
    if not text:
        return default
    m = re.match(r"^cfg(\d+)$", text)
    if m:
        return "cfg%s" % int(m.group(1))
    if text.isdigit():
        return "cfg%s" % int(text)
    return default


def _cfg_ids_in_path(path):
    """Return set of cfg indices found in full path or basename."""
    return {int(m.group(1)) for m in _CFG_TOKEN_RE.finditer(str(path or ""))}


def _select_fw_images(logger, images, cfg="cfg1"):
    """Pick all_image*.bin by --cfg; compatible with new/old layouts.

    - Only one cfg (or no cfg token) in package → keep all images (no cfg filter).
    - Multiple cfgs (cfg0/cfg1/cfg2/…) → keep images matching --cfg (default cfg1).
    - encrypt skipped.
    """
    images = [
        f for f in (images or [])
        if f and "encrypt" not in os.path.basename(f)
    ]
    if not images:
        return []
    cfgs_seen = set()
    for f in images:
        cfgs_seen |= _cfg_ids_in_path(f)
    if len(cfgs_seen) <= 1:
        logger.info(
            "[flash] cfg layout: single/none (seen=%s); keep %s image(s)",
            sorted(cfgs_seen) if cfgs_seen else [], len(images),
        )
        return images
    want = _normalize_cfg(cfg)
    want_n = int(want[3:])  # strip "cfg"
    filtered = [f for f in images if want_n in _cfg_ids_in_path(f)]
    if not filtered:
        logger.warning(
            "[flash] multi-cfg %s but no image for %s; keep all %s",
            sorted(cfgs_seen), want, len(images),
        )
        return images
    logger.info(
        "[flash] multi-cfg %s → select %s → %s image(s)",
        sorted(cfgs_seen), want, len(filtered),
    )
    for f in filtered:
        logger.info("[flash]   keep: %s", f)
    return filtered

def upload_fw(logger, ip, username, password, platform='yunxi', cfg='cfg1', fw_tar=None, run_dir=None):
    """
    上传固件镜像文件到目标设备
    :param cfg: 配置 cfg0/cfg1/cfg2；多配置时默认 cfg1，单配置不筛选
    :param fw_tar: 固件镜像文件路径
    :param run_dir: 可选；解压目录所在的隔离 run 根目录
    :param logger: 日志对象
    :param ip: 目标设备ip
    :param username: 目标设备用户名
    :param password: 目标设备密码
    """
    if not fw_tar:
        fw_tar = _latest_output_tar() or _build_path("output.tar.gz")
    fw_tar = os.path.abspath(str(fw_tar))
    if run_dir:
        extract_base = run_dir
    else:
        # Prefer sibling of tar when already under runs/<id>/; else new run dir.
        parent = os.path.dirname(fw_tar)
        if os.path.basename(os.path.dirname(parent)) == "runs":
            extract_base = parent
        else:
            _rid, extract_base = _fw_local_run_dir()
    extract_dir = os.path.join(extract_base, "output")
    # 查找all_image文件
    ret, msg = callcmd(
        logger,
        'rm -rf %s; mkdir -p %s; tar xf %s -C %s' % (
            shlex.quote(extract_dir), shlex.quote(extract_dir),
            shlex.quote(fw_tar), shlex.quote(extract_dir),
        ),
    )
    # git 编译包通常没有 md5.txt；svn 回退包若带清单则再核一次。
    verify_fw_md5(logger, extract_dir, required=False)
    all_image_list = _select_fw_images(logger, get_all_image(dirpath=extract_dir), cfg=cfg)
    #删除残留文件
    ret = remotecmd(f"rm -rf /home/{diagnostics_tools}/*.bin", logger, ip, username, password)
    if ret != 0:
        raise Exception("Delete residual files failed.")
    else:
        logger.info("Delete residual files succeed.")
    remote_paths = []
    for file in all_image_list:
        remote_name = "%s__%s" % (
            os.path.basename(os.path.dirname(os.path.abspath(file))) or "img",
            os.path.basename(file),
        )
        remote_path = f"/home/{diagnostics_tools}/{remote_name}"
        ret = remotecp(file, remote_path, logger, action="put", ip=ip, username=username, password=password)
        if ret != 0:
            raise Exception(f"Upload firmware image {os.path.basename(file)} to target device failed.")
        logger.info(f"Upload firmware image {os.path.basename(file)} to target device succeed.")
        remote_paths.append(remote_path)
    return sorted(remote_paths)

def run_parallel(q, processes, join_timeout, total_timeout):
    for p in processes:
        p.start()
    start = time.time()
    pending = list(processes)
    return_sum = 0
    while pending:
        if total_timeout and (time.time() - start) > total_timeout:
            for p in pending:
                if p.is_alive():
                    p.terminate()
            for p in pending:
                p.join(timeout=5)
            raise RuntimeError(f"parallel execution timeout after {total_timeout}s")
        next_pending = []
        for p in pending:
            if p.is_alive():
                p.join(timeout=join_timeout)
                if p.is_alive():
                    next_pending.append(p)
                else:
                    return_sum += q.get()
            else:
                return_sum += q.get()
        pending = next_pending
        if pending:
            time.sleep(join_timeout)
    return return_sum

def call_remote(q, cmd, logger, ip, username, password, timeout=120):
    # flash can run for many minutes; keep SSH session alive for whole flash window
    ret = remotecmd(
        cmd, logger, ip, username, password,
        timeout=timeout, connect_timeout=30, cmd_timeout=timeout,
    )
    q.put(ret if isinstance(ret, int) else 1)

def _pair_uart_image(pair):
    """Normalize pair to (uart, image, switch_id|None)."""
    if not pair:
        return None, None, None
    if len(pair) >= 3:
        return pair[0], pair[1], pair[2]
    return pair[0], pair[1], None


def _board_tag(switch_id, fallback_index=0, sid_counts=None, mep_bdf=""):
    """SID 唯一→sw-{sid}；同 sid/未知→sw-{index}-b{bus} / sw-i{Index}。"""
    try:
        from collections import Counter
        from comm.resolve_uart_map import board_label_for_switch
        counts = sid_counts
        if counts is None and switch_id is not None:
            counts = Counter({str(int(switch_id)): 1})
        return board_label_for_switch(
            {
                "switch_id": switch_id,
                "index": fallback_index,
                "mep_bdf": mep_bdf,
            },
            counts or {},
        )
    except Exception:
        if switch_id is None:
            return "sw-i%s" % int(fallback_index)
        return "sw-%s" % int(switch_id)


def _validate_arguments(logger, uart_pairs):
    if not uart_pairs:
        logger.error("Please specify uart and firmware image pairs")
        return False
    if len(uart_pairs) > 4:
        logger.error("Too many firmware image/uart pairs (max 4)")
        return False
    for pair in uart_pairs:
        uart, image, _sid = _pair_uart_image(pair)
        if not uart or not image:
            logger.error("Invalid uart/image pair")
            return False
    return True


def _remote_path_exists(logger, ip, username, password, path):
    rc = remotecmd(
        "test -f %s" % shlex.quote(str(path)),
        logger, ip, username, password, quiet=True,
    )
    return rc == 0


def _image_switch_index(image_path):
    """Infer switch index from path like .../lenovo_sw0_01.00.54.31/all_image.bin → 0."""
    text = str(image_path or "")
    m = re.search(r"(?:^|[_/-])sw(\d+)(?:[_/-]|$)", text, re.I)
    if m:
        return int(m.group(1))
    m = re.search(r"switch[_-]?(\d+)", text, re.I)
    if m:
        return int(m.group(1))
    return None


def _build_auto_uart_pairs(
    logger, images, mapped_uarts, map_detail, switch_count, inventory_rows=None,
):
    """Pair images to UARTs；与 lane_margin 同源：选口 SID→SN→MEP。

    mapped_uarts / map_detail come from reboottest.resolve_uart_map.
    inventory_rows: diagnostics --list 行（含 fw_version / pci_addr / index）。
    """
    from collections import Counter
    from comm.resolve_uart_map import (
        pick_uart_for_switch, ok_uart_ports, board_label_for_switch, inventory_row_as_sw,
    )

    payload = (map_detail or {}).get("payload") or {}
    probes = list(payload.get("probes") or [])
    by_id = dict(payload.get("by_switch_id") or {})
    rows = list(inventory_rows or payload.get("inventory") or [])
    sid_counts = Counter(str(r.get("switch_id")) for r in rows) if rows else Counter()

    ok_probes = [
        p for p in probes
        if p.get("ok") and p.get("port") and p.get("switch_id") is not None
    ]
    if not ok_probes:
        for i, port in enumerate(mapped_uarts or []):
            if port:
                ok_probes.append(
                    {"port": port, "ok": True, "switch_id": i, "sn": None, "fw": None, "error": None}
                )
                by_id.setdefault(str(i), port)
                payload.setdefault("by_switch_id", {})[str(i)] = port

    uart_ok_count = len(ok_uart_ports(payload) or [p["port"] for p in ok_probes])
    logger.info(
        "[flash] auto-uart: ok=%s switch_count=%s by_sid=%s",
        uart_ok_count, switch_count, by_id,
    )
    for p in probes or ok_probes:
        logger.info(
            "[flash]   %s ok=%s sid=%s fw=%s sn=%s err=%s",
            p.get("port"), p.get("ok"), p.get("switch_id"),
            p.get("fw"), p.get("sn"), p.get("error"),
        )
    if uart_ok_count < int(switch_count):
        raise RuntimeError(
            "auto-detected UART count (%s) < switch count (%s); "
            "refuse to flash (need one usable UART per switch)"
            % (uart_ok_count, switch_count)
        )

    images = list(images or [])
    tagged = [(_image_switch_index(img) is not None) for img in images]
    if len(images) == 1 and not tagged[0] and int(switch_count) > 1:
        logger.info(
            "[flash] single shared all_image for %s switches; reuse same image",
            switch_count,
        )
        images = images * int(switch_count)

    def _find_row_for_image(img, used_indexes):
        idx = _image_switch_index(img)
        if idx is not None:
            for r in rows:
                try:
                    if int(r.get("index")) == int(idx) and int(r.get("index")) not in used_indexes:
                        return r
                except (TypeError, ValueError):
                    pass
            # sid 冲突时 index 更准；再试 switch_id==idx 且未用
            for r in rows:
                try:
                    if int(r.get("switch_id")) == int(idx) and int(r.get("index")) not in used_indexes:
                        return r
                except (TypeError, ValueError):
                    pass
        for r in rows:
            try:
                if int(r.get("index")) not in used_indexes:
                    return r
            except (TypeError, ValueError):
                continue
        return None

    pairs = []
    used_ports = set()
    used_indexes = set()

    # 优先：inventory + pick_uart_for_switch（SID→SN→MEP→FW）
    if rows:
        for img in images:
            row = _find_row_for_image(img, used_indexes)
            if row is None:
                logger.warning("[flash] no inventory row left for image %s", img)
                break
            sw = inventory_row_as_sw(row)
            port, how = pick_uart_for_switch(sw, payload, used_ports)
            if not port:
                raise RuntimeError(
                    "no UART for switch idx=%s sid=%s fw=%s image=%s"
                    % (row.get("index"), sw.get("switch_id"), sw.get("fw"), img)
                )
            used_ports.add(port)
            try:
                used_indexes.add(int(row.get("index")))
            except (TypeError, ValueError):
                pass
            sid = sw.get("switch_id")
            board = board_label_for_switch(sw, sid_counts)
            pairs.append((port, img, sid))
            logger.info(
                "[flash] pair board=%s uart=%s <-> image=%s (%s, idx=%s bdf=%s)",
                board, port, img, how, row.get("index"), sw.get("mep_bdf") or "-",
            )
        if pairs:
            return pairs

    # 无 inventory 时退回：按 sid 多口列表 / 空闲 probe 轮询
    by_id_list = {}
    for p in ok_probes:
        sid = str(int(p["switch_id"]))
        by_id_list.setdefault(sid, [])
        if p["port"] not in by_id_list[sid]:
            by_id_list[sid].append(p["port"])
    for sid, port in by_id.items():
        if port:
            by_id_list.setdefault(str(sid), [])
            if port not in by_id_list[str(sid)]:
                by_id_list[str(sid)].append(port)

    used_ports = set()
    for img in images:
        sid = _image_switch_index(img)
        port = None
        if sid is not None:
            for c in (by_id_list.get(str(sid)) or []):
                if c not in used_ports:
                    port = c
                    break
        if port is None:
            for p in sorted(ok_probes, key=lambda x: (int(x["switch_id"]), str(x["port"]))):
                if p["port"] not in used_ports:
                    port = p["port"]
                    sid = p.get("switch_id")
                    logger.warning(
                        "[flash] image %s has no swN match; fallback uart %s (sid=%s)",
                        img, port, sid,
                    )
                    break
        if not port:
            raise RuntimeError("no free UART left for image: %s" % img)
        used_ports.add(port)
        pairs.append((port, img, sid))
        logger.info(
            "[flash] pair board=%s uart=%s <-> image=%s",
            _board_tag(sid, fallback_index=len(pairs) - 1, sid_counts=sid_counts),
            port, img,
        )

    unique_imgs = list(dict.fromkeys(images))
    if len(pairs) < int(switch_count) and len(unique_imgs) == 1:
        shared = unique_imgs[0]
        for p in sorted(ok_probes, key=lambda x: (int(x["switch_id"]), str(x["port"]))):
            if len(pairs) >= int(switch_count):
                break
            if p["port"] in used_ports:
                continue
            sid = p.get("switch_id")
            used_ports.add(p["port"])
            pairs.append((p["port"], shared, sid))
            logger.info(
                "[flash] pair board=%s uart=%s <-> shared image=%s",
                _board_tag(sid, fallback_index=len(pairs) - 1, sid_counts=sid_counts),
                p["port"], shared,
            )
    return pairs


def _auto_map_uart_pairs(logger, ip, username, password, images, diag_bin, cmd_timeout=40):
    """Reuse reboottest: collect_switch_inventory + resolve_uart_map, then pair images."""
    from stress.reboottest.runner import collect_switch_inventory
    from stress.reboottest.remote_checks import resolve_uart_map

    rows = collect_switch_inventory(
        logger, ip, username, password, diag_bin,
        cmd_timeout=90, retries=20, retry_delay=8, require_rows=True,
    )
    switch_count = len(rows or [])
    logger.info("[flash] switch inventory count=%s", switch_count)

    uart_sw0, uart_sw1, uart_sw2, uart_sw3, detail = resolve_uart_map(
        logger, ip, username, password, connect_timeout=30, diag_tool_name=diag_bin,
        uart1=None, uart2=None, uart3=None, uart4=None, cmd_timeout=cmd_timeout,
    )
    if (detail or {}).get("fallback") or (detail or {}).get("skipped"):
        raise RuntimeError("uart auto-map failed: %s" % detail)
    return _build_auto_uart_pairs(
        logger, images,
        (uart_sw0, uart_sw1, uart_sw2, uart_sw3),
        detail, switch_count,
        inventory_rows=rows,
    )


def _is_fw_archive(path):
    name = str(path or "").lower()
    return name.endswith((".tar.gz", ".tgz", ".tar", ".zip"))


_MD5_LINE_RE = re.compile(
    r"^(?P<hash>[0-9a-fA-F]{32})(?:\s+\*|\s+)(?P<path>.+?)\s*$"
)


def _md5_file(path):
    digest = hashlib.md5()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_md5_manifest(text):
    """Parse md5sum-style lines: ``<32 hex>  <relative path>``."""
    rows = []
    for lineno, raw in enumerate((text or "").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = _MD5_LINE_RE.match(line)
        if not match:
            raise ValueError(
                "md5.txt line %s is not '<md5> <path>': %s" % (lineno, raw.rstrip())
            )
        rel = match.group("path").strip().replace("\\", "/")
        if rel.startswith("./"):
            rel = rel[2:]
        rows.append((match.group("hash").lower(), rel, lineno))
    return rows


def _find_md5_manifests(root):
    """Shallowest md5.txt files under the extracted package."""
    root = os.path.abspath(root)
    found = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            if name.lower() == "md5.txt":
                found.append(os.path.join(dirpath, name))
    if not found:
        return []
    found.sort(key=lambda p: (p.count(os.sep), p))
    depth = found[0].count(os.sep)
    return [p for p in found if p.count(os.sep) == depth]


def verify_fw_md5(logger, extract_dir, required=True):
    """Check every file listed in the package md5.txt.

    Layout differs by platform; the manifest paths are relative to the
    directory that contains md5.txt. Missing manifest fails only when
    ``required`` (svn export and a user-specified release archive).
    """
    manifests = _find_md5_manifests(extract_dir)
    if not manifests:
        if required:
            raise RuntimeError(
                "firmware package missing md5.txt under %s" % extract_dir
            )
        logger.info("[fw-md5] no md5.txt under %s; skip", extract_dir)
        return
    for manifest in manifests:
        base = os.path.abspath(os.path.dirname(manifest))
        logger.info("[fw-md5] verify %s", manifest)
        with open(manifest, "r", encoding="utf-8", errors="replace") as fh:
            rows = parse_md5_manifest(fh.read())
        if not rows:
            raise RuntimeError("md5.txt is empty: %s" % manifest)
        bad = []
        for digest, rel, lineno in rows:
            parts = [p for p in rel.split("/") if p not in ("", ".")]
            if not parts or any(p == ".." for p in parts) or rel.startswith("/"):
                bad.append("line %s path is not inside the package: %s" % (lineno, rel))
                continue
            path = os.path.abspath(os.path.normpath(os.path.join(base, *parts)))
            if os.path.commonpath([base, path]) != base:
                bad.append("line %s path escapes the package: %s" % (lineno, rel))
                continue
            if not os.path.isfile(path):
                bad.append("missing %s" % rel)
                continue
            got = _md5_file(path)
            if got != digest:
                bad.append("mismatch %s expect=%s got=%s" % (rel, digest, got))
            else:
                logger.info("[fw-md5] ok %s", rel)
        if bad:
            raise RuntimeError(
                "firmware md5 check failed (%s):\n%s" % (manifest, "\n".join(bad))
            )
        logger.info("[fw-md5] %s file(s) match %s", len(rows), manifest)


def _extract_fw_archive(logger, archive_path, platform='yunxi', cfg='cfg1', run_dir=None):
    """Extract local fw archive and return all_image*.bin paths (new/old cfg layout)."""
    archive_path = os.path.abspath(str(archive_path))
    if not os.path.isfile(archive_path):
        raise FileNotFoundError("firmware archive not found: %s" % archive_path)
    base = os.path.basename(archive_path)
    for suf in (".tar.gz", ".tgz", ".tar", ".zip"):
        if base.lower().endswith(suf):
            base = base[: -len(suf)]
            break
    if run_dir is None:
        _rid, run_dir = _fw_local_run_dir()
    extract_dir = os.path.join(run_dir, "fw_extract", base)
    callcmd(logger, 'rm -rf %s; mkdir -p %s' % (shlex.quote(extract_dir), shlex.quote(extract_dir)))
    if archive_path.lower().endswith(".zip"):
        ret, msg = callcmd(
            logger,
            "unzip -oq %s -d %s" % (shlex.quote(archive_path), shlex.quote(extract_dir)),
        )
    else:
        ret, msg = callcmd(
            logger,
            "tar xf %s -C %s" % (shlex.quote(archive_path), shlex.quote(extract_dir)),
        )
    if not ret:
        raise RuntimeError("extract firmware archive failed: %s (%s)" % (archive_path, msg))
    verify_fw_md5(logger, extract_dir, required=True)
    filtered = _select_fw_images(logger, get_all_image(dirpath=extract_dir), cfg=cfg)
    if not filtered:
        raise RuntimeError("no all_image*.bin found in archive: %s" % archive_path)
    logger.info(
        "[flash] archive %s -> %s image(s): %s",
        archive_path, len(filtered), ", ".join(filtered),
    )
    return filtered


def _prepare_flash_images(
    logger, ip, username, password, image_paths, remote_dir="/home",
    platform='yunxi', cfg='cfg1',
):
    """Resolve user fw inputs and upload to DUT.

    Accepts:
    - Local archive (.tar.gz/.tgz/.tar/.zip): extract → all_image*.bin → upload
    - Local firmware .bin: upload with unique remote name
    - Absolute path already on DUT: use as-is
    """
    _rid, prep_run_dir = _fw_local_run_dir()
    expanded = []
    for raw in image_paths or []:
        path = str(raw or "").strip()
        if not path:
            continue
        if os.path.isfile(path) and _is_fw_archive(path):
            expanded.extend(
                _extract_fw_archive(
                    logger, path, platform=platform, cfg=cfg, run_dir=prep_run_dir,
                )
            )
            continue
        expanded.append(path)

    remote_images = []
    for path in expanded:
        if os.path.isabs(path) and not os.path.isfile(path) and _remote_path_exists(
            logger, ip, username, password, path
        ):
            logger.info("Use DUT-local firmware image: %s", path)
            remote_images.append(path)
            continue
        if not os.path.isfile(path):
            # Absolute path may exist only on DUT.
            if os.path.isabs(path) and _remote_path_exists(logger, ip, username, password, path):
                logger.info("Use DUT-local firmware image: %s", path)
                remote_images.append(path)
                continue
            raise FileNotFoundError(
                "firmware image not found locally and not on DUT: %s" % path
            )
        parent = os.path.basename(os.path.dirname(os.path.abspath(path))) or "img"
        remote_name = "%s__%s" % (parent, os.path.basename(path))
        remote_path = "%s/%s" % (remote_dir.rstrip("/"), remote_name)
        logger.info("Upload firmware image %s -> %s", path, remote_path)
        rc = remotecp(
            path, remote_path, logger, action="put",
            ip=ip, username=username, password=password,
        )
        if rc != 0:
            raise RuntimeError(
                "upload firmware image failed: %s -> %s rc=%s" % (path, remote_path, rc)
            )
        remote_images.append(remote_path)
    return remote_images


def _resolve_diag_tool_path(tool_override=None):
    """Return diagnostics binary path as used on DUT (absolute or under /home)."""
    from stress.reboottest.remote_checks import resolve_diag_bin
    tool = str(tool_override or diagnostics_tools or "").strip()
    if not tool:
        raise RuntimeError("diagnostics tool not configured")
    return resolve_diag_bin(tool)


def flash_all_image(
    logger, ip, username, password,
    uart1=None, uart2=None, uart3=None, uart4=None,
    cfg='cfg1', images=[], flash_timeout=1800, diag_bin=None,
):
    """
    烧录所有项目的固件镜像文件。

    UART 默认自动对应 Switch ID（无需 --uart1..--uart4）。
    若自动识别的可用串口数 < diagnostics --list 的 switch 数，直接报错。
    显式传入 uart1..uart4 时仍可用作覆盖（最多 4 路）。

    :return: (ok: bool, uart_pairs: list[(uart, image, switch_id)])
    """
    if len(images) == 0 or len(images) > 4:
        logger.error("Please specify firmware image path (1 to 4 images).")
        return False, []


    tool_bin = diag_bin or _resolve_diag_tool_path()
    ordered_uarts = [uart1, uart2, uart3, uart4]
    manual = [u for u in ordered_uarts if u]
    uart_pairs = []

    if manual and len(manual) >= len(images):
        # Explicit override: uart1↔image0/sw-0 ... uart4↔image3/sw-3
        for i, img in enumerate(images):
            if i >= len(ordered_uarts) or not ordered_uarts[i]:
                logger.error("uart/image count mismatch for explicit uart override")
                return False, []
            want_sid = _image_switch_index(img)
            sid = want_sid if want_sid is not None else i
            uart_pairs.append((ordered_uarts[i], img, sid))
        logger.info("[flash] using explicit uart override: %s", uart_pairs)
    else:
        # Auto map via reboottest: collect_switch_inventory + resolve_uart_map
        try:
            uart_pairs = _auto_map_uart_pairs(
                logger, ip, username, password, images, tool_bin, cmd_timeout=40,
            )
        except Exception as e:
            logger.error("Auto UART mapping failed: %s", e)
            return False, []

    if not _validate_arguments(logger, uart_pairs):
        return False, []

    if len(uart_pairs) != len(images):
        logger.error(
            "uart/image count mismatch: %s uart(s) vs %s image(s)",
            len(uart_pairs), len(images),
        )
        return False, []

    cmd_list = []
    for idx, pair in enumerate(uart_pairs):
        uart, fw_image, sid = _pair_uart_image(pair)
        board = _board_tag(sid, fallback_index=idx)
        remote_cmd = (
            "cd /home && python3 flash_fw.py "
            "--tool %s --uart %s --board %s --fw-image-path %s --flash-timeout %s"
            % (
                shlex.quote(tool_bin),
                shlex.quote(uart),
                shlex.quote(board),
                shlex.quote(fw_image),
                flash_timeout,
            )
        )
        cmd_list.append(remote_cmd)
        logger.info("[flash] queue %s uart=%s image=%s", board, uart, fw_image)

    # Two different budgets:
    # - --flash-timeout: DUT-side flash_fw.py progress/wait
    # - ssh_timeout: SSH session that wraps remote flash_fw.py (must be >= flash-timeout)
    ssh_timeout = max(300, int(flash_timeout) + 300)
    logger.info(
        "[flash] start parallel flash: flash_timeout=%ss, ssh_cmd_timeout=%ss, pairs=%s",
        flash_timeout, ssh_timeout, len(cmd_list),
    )
    processes = []
    q = Queue()
    processes += [
        Process(
            target=call_remote,
            args=(q, cmd, logger, ip, username, password, ssh_timeout),
        )
        for cmd in cmd_list
    ]

    try:
        ret = run_parallel(q, processes, 5, ssh_timeout + 60)
    except Exception as e:
        logger.error("Update firmware image aborted: %s" % e)
        return False, uart_pairs
    if ret != 0:
        logger.error("Update firmware image failed.")
        return False, uart_pairs
    logger.info("Update firmware image succeed.")
    return True, uart_pairs

# all_image.bin = header + spl + fw_image; ASCII FW version at 0x1000.
# fw_image.bin version banner is at file start (offset 0).
IMAGE_VERSION_OFFSET = 0x1000
IMAGE_VERSION_MAX_LEN = 64


def _image_version_offset(image_path):
    """Offset of ASCII version banner: fw_image@0, all_image@0x1000."""
    base = os.path.basename(str(image_path or "")).lower()
    if "all_image" in base:
        return IMAGE_VERSION_OFFSET
    if "fw_image" in base or base == "fw.bin":
        return 0
    return IMAGE_VERSION_OFFSET


def _parse_version_bytes(raw):
    """Decode null-terminated printable version from image header bytes.

    Prefer dotted FW like 01.00.53.71 even when header is
    'yunduv.01.00.53.71.c1a83.261014'. Return None for noise/whitespace.
    """
    if not raw:
        return None
    text = raw.split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
    text = "".join(ch for ch in text if ch.isprintable()).strip()
    if not text:
        return None
    m = re.search(r"(\d+\.\d+\.\d+\.\d+)", text)
    if m:
        return m.group(1)
    return None


def _read_version_from_image_local(image_path):
    path = str(image_path or "")
    if not path or not os.path.isfile(path):
        return None
    offset = _image_version_offset(path)
    with open(path, "rb") as f:
        f.seek(offset)
        return _parse_version_bytes(f.read(IMAGE_VERSION_MAX_LEN))


def _read_version_from_image_remote(logger, ip, username, password, image_path):
    """Read embedded version from DUT-local image via remote python."""
    path = str(image_path or "").strip()
    if not path:
        return None
    offset = _image_version_offset(path)
    snippet = (
        "import sys;f=open(sys.argv[1],'rb');f.seek(%d);r=f.read(%d);"
        "print(r.split(b'\\x00',1)[0].decode('ascii','ignore'))"
        % (offset, IMAGE_VERSION_MAX_LEN)
    )
    py = "python3 -c %s %s" % (shlex.quote(snippet), shlex.quote(path))
    try:
        from stress.reboottest.utils import remote_capture_output
        rc, out, _err = remote_capture_output(logger, ip, username, password, py, timeout=30)
        if rc == 0:
            return _parse_version_bytes((out or "").strip().encode("ascii", errors="ignore"))
    except Exception:
        pass
    local = _run_path(logger, "image_ver_out.txt")
    remotecmd(
        "(%s) > /tmp/image_ver_out.txt 2>&1" % py,
        logger, ip, username, password, quiet=True,
    )
    remotecp(local, "/tmp/image_ver_out.txt", logger, action="get", ip=ip, username=username, password=password)
    if os.path.isfile(local):
        with open(local, "r", errors="ignore") as f:
            return _parse_version_bytes(f.read().strip().encode("ascii", errors="ignore"))
    return None


def _read_version_from_image(logger, image_path, ip=None, username=None, password=None):
    """Prefer local file; else read from DUT. Offset depends on image type."""
    offset = _image_version_offset(image_path)
    ver = _read_version_from_image_local(image_path)
    if ver:
        return ver, "image@0x%x" % offset
    if ip and username is not None and password is not None:
        ver = _read_version_from_image_remote(logger, ip, username, password, image_path)
        if ver:
            return ver, "image@0x%x(remote)" % offset
    return None, None


def _extract_expected_version(filename_noext, release='debug'):
    """Fallback when image header cannot be read: parse from filename."""
    filename_noext = str(filename_noext or '').strip()
    if release == 'release':
        parts = filename_noext.split('-')
        if len(parts) > 1:
            return parts[1]
        return filename_noext
    # Prefer dotted version embedded in name, e.g. lenovo_sw0_01.00.54.31
    m = re.search(r"(\d+\.\d+\.\d+\.\d+)", filename_noext)
    if m:
        return m.group(1)
    tokens = filename_noext.split('.')
    return tokens[-1] if tokens else filename_noext


def check_fw_version(logger, ip, username, password, image_path, release='debug', index=0, diag_bin=None):
    cur_version = get_cur_devinfo(logger, ip, username, password, index, diag_bin=diag_bin)
    version_file = _run_path(logger, "version_all")
    with open(version_file, 'a+') as f:
        cur_len = f.tell()
        if cur_len == 0:
            f.write(cur_version)
        else:
            f.write('&&' + cur_version)

    expected, src = _read_version_from_image(logger, image_path, ip, username, password)
    if not expected:
        basename = _image_basename(image_path)
        expected = _extract_expected_version(basename, release)
        src = "filename:%s" % basename
    # Normalize both sides to dotted N.N.N.N when present.
    exp_core = expected
    m = re.search(r"(\d+\.\d+\.\d+\.\d+)", str(expected or ""))
    if m:
        exp_core = m.group(1)
    cur_core = cur_version
    m = re.search(r"(\d+\.\d+\.\d+\.\d+)", str(cur_version or ""))
    if m:
        cur_core = m.group(1)
    logger.info(
        "Current device firmware version is %s, expected is %s (core=%s, source=%s)",
        cur_version, expected, exp_core, src,
    )
    if release == 'debug':
        ok = bool(exp_core) and (exp_core in str(cur_version) or exp_core == cur_core)
    else:
        ok = bool(exp_core) and cur_core.strip() == exp_core
    if ok:
        logger.info("Firmware version is same as target device.")
        return True
    logger.error("Firmware version is not same as target device.")
    return False


def _image_basename(image_path):
    base = os.path.basename(str(image_path))
    for ext in ('.tar.gz', '.bin', '.zip'):
        if base.endswith(ext):
            base = base[:-len(ext)]
            break
    return base


def _verify_flashed_versions(logger, ip, username, password, uart_pairs, release, diag_bin=None):
    """Verify FW version per flashed image; expected version from image@0x1000."""
    for index, pair in enumerate(uart_pairs or []):
        _uart, image, sid = _pair_uart_image(pair)
        # Prefer Switch ID as diagnostics -i index when known.
        dev_index = int(sid) if sid is not None else index
        logger.info(
            "[flash] verify board=%s image=%s diag_index=%s",
            _board_tag(sid, fallback_index=index), image, dev_index,
        )
        ok = check_fw_version(
            logger, ip, username, password, image,
            release=release, index=dev_index, diag_bin=diag_bin,
        )
        if not ok:
            return False
    return True


def get_cur_devinfo(logger, ip, username, password, index=0, diag_bin=None):
    """获取当前设备信息（优先使用 flash 时指定的 diagnostics 绝对路径）。"""
    from stress.reboottest.remote_checks import resolve_diag_bin
    tool = resolve_diag_bin(diag_bin or diagnostics_tools)
    if not tool:
        raise Exception("diagnostics tool not configured for version check")
    if tool.startswith("/"):
        remote_cmd = "%s -i %s devinfo > /tmp/devinfo.txt" % (shlex.quote(tool), int(index))
        remote_devinfo = "/tmp/devinfo.txt"
    else:
        remote_cmd = "cd %s && ./diagnostics -i %s devinfo > devinfo.txt" % (
            shlex.quote(str(diagnostics_tools)), int(index),
        )
        remote_devinfo = "%s/devinfo.txt" % diagnostics_tools
    ret = remotecmd(remote_cmd, logger, ip, username, password)
    if ret != 0:
        raise Exception("Get current device info failed.")
    logger.info("Get current device info succeed.")
    local_devinfo = _run_path(logger, "devinfo_i%s.txt" % int(index))
    remotecp(local_devinfo, remote_devinfo, logger, ip=ip, username=username, password=password, action="get")
    ret, msg = callcmd(logger, f"cat {local_devinfo} | grep -a 'FW Version:'")
    if not ret:
        raise Exception("Get current device info failed.")
    ret, msg = callcmd(logger, f"cat {local_devinfo} | grep -a 'FW Version:' | awk '{{print $3}}'")
    return msg.strip().replace('\x00', '')

def flashfw_main(
    logger, ip, username, password,
    fw_image_path1=None, fw_image_path2=None, fw_image_path3=None, fw_image_path4=None,
    git_or_svn='git', projectname='yunduv', platform='yunxi',
    uart1=None, uart2=None, uart3=None, uart4=None,
    cfg='cfg1', release='debug', config='comm/config/lab_config.yaml', tool=None,
    flash_timeout=1800, fw_tar=None, compile_timeout=None,
    bmc_ip=None, bmc_user=None, bmc_pass=None,
    fw_branch='master',
    ssh_timeout=120, cmd_timeout=40, wait_os_timeout=900, post_wait=90,
):
    """
    烧录所有项目的固件镜像文件
    :param fw_tar: 本地固件压缩包（.tar.gz/.zip），解压后上传 all_image*.bin 到 DUT
    :param fw_image_path1..4: 本地/DUT 固件 .bin，或本地压缩包路径（最多 4 路 / sw-0..sw-3）
    :param tool: diagnostics 包名或 DUT 上二进制路径；默认读 lab_config.yaml
    :param compile_timeout: 编译机 clone/build/pack SSH 超时（秒）；覆盖 lab_config.yaml
    :param fw_branch: git 编译前切换的分支短名（默认 master → remotes/origin/master）
    :return: 烧录成功返回True，烧录失败返回False
    """
    from stress.reboottest.runner import prepare_host_support_files
    from stress.reboottest.remote_checks import reboot_and_wait_os, resolve_diag_bin
    from stress.reboottest.result_model import IterationFailure
    from comm.config_loader import resolve_diagnostics_zip

    load_config(config)
    global compile_cmd_timeout
    if compile_timeout is not None:
        try:
            compile_cmd_timeout = max(60, int(compile_timeout))
        except (TypeError, ValueError):
            pass
    if not all([ip, username, password]):
        raise RuntimeError("flash mode requires host/username/password")
    base_dir = os.path.dirname(os.path.abspath(__file__))
    remotecp(f"{base_dir}/flash_fw.py", f"/home/flash_fw.py", logger, ip=ip, username=username, password=password, action="put")

    # Prefer explicit --tool absolute path; else package name → same prepare as reboottest.
    effective_tool = str(tool or diagnostics_tools or "").strip()
    diag_bin = None
    support_pkg = effective_tool
    if effective_tool.startswith("/") and effective_tool.rstrip("/").endswith("diagnostics"):
        diag_bin = effective_tool
        if not _remote_path_exists(logger, ip, username, password, diag_bin):
            raise Exception("diagnostics binary not found on DUT: %s" % diag_bin)
        logger.info("Use DUT diagnostics binary: %s", diag_bin)
        support_pkg = str(diagnostics_tools or "").strip() or "diagnostics"
    try:
        pkg, zip_path = resolve_diagnostics_zip(name=support_pkg)
        pkg = prepare_host_support_files(
            logger, ip, username, password, pkg, diag_zip=zip_path,
        )
    except IterationFailure as e:
        logger.error("Prepare host support files failed: %s", e)
        return False
    except Exception as e:
        logger.error("Resolve/prepare diagnostics failed: %s", e)
        return False
    if diag_bin is None:
        diag_bin = resolve_diag_bin(pkg) or _resolve_diag_tool_path(pkg)
    logger.info("[flash] host support ready; diag=%s", diag_bin)

    # User-specified local archive and/or firmware files → upload to DUT.
    user_inputs = []
    if fw_tar:
        user_inputs.append(fw_tar)
    for p in (fw_image_path1, fw_image_path2, fw_image_path3, fw_image_path4):
        if p:
            user_inputs.append(p)

    all_images = []
    if user_inputs:
        try:
            all_images = _prepare_flash_images(
                logger, ip, username, password, user_inputs,
                platform=platform, cfg=cfg,
            )
        except Exception as e:
            logger.error("Prepare/upload user firmware failed: %s", e)
            return False
    else:
        if git_or_svn == 'git':
            compiled_tar = get_fw_image_from_compile(
                projectname, platform, logger, release_type=release, branch=fw_branch or "master",
            )
            if not compiled_tar:
                logger.error("source compile fail.")
                return False
            all_images = upload_fw(logger, ip, username, password, platform=platform, cfg=cfg, fw_tar=compiled_tar)
        elif git_or_svn == 'svn':
            svn_ok, update_files = check_svn_update(
                logger, platform=platform, projectname=projectname, release=release,
            )
            if not svn_ok:
                logger.warning("Check svn update failed, fallback to existing local builds if available.")
            if svn_ok and not update_files:
                logger.warning("No new svn update found, fallback to existing local builds if available.")
            if svn_ok and update_files:
                try:
                    all_images = get_fw_image_from_svn(update_files, logger, ip, username, password, projectname=projectname, platform=platform, cfg=cfg, release=release)
                except Exception as e:
                    logger.warning(f"Get fw image from svn failed: {e}")
            if not all_images:
                fallback_tar = _latest_output_tar()
                if not fallback_tar or not os.path.exists(fallback_tar):
                    logger.error("No svn fw image available and no compiled output.tar.gz found.")
                    return False
                logger.info(f"Use existing compiled image tar: {fallback_tar}")
                all_images = upload_fw(logger, ip, username, password, platform=platform, cfg=cfg, fw_tar=fallback_tar)
        else:
            logger.error(f"Unsupported git_or_svn: {git_or_svn}")
            return False

    if not all_images:
        logger.error("No firmware image resolved for flashing.")
        return False
    logger.info("[flash] images ready on DUT: %s", all_images)

    flash_ret, uart_pairs = flash_all_image(
        logger, ip, username, password,
        uart1=uart1, uart2=uart2, uart3=uart3, uart4=uart4, cfg=cfg,
        images=all_images, flash_timeout=flash_timeout, diag_bin=diag_bin,
    )
    if not flash_ret:
        logger.error("Flash firmware image to target device failed.")
        return False
    logger.info("Flash firmware image to target device succeed.")

    # Post-flash: SW re-enum may break soft shutdown — prefer BMC (after_flash=True).
    try:
        reboot_and_wait_os(
            logger, ip, username, password,
            timeout=int(wait_os_timeout or 900),
            ssh_timeout=int(ssh_timeout or 120),
            cmd_timeout=int(cmd_timeout or 40),
            post_wait=int(post_wait if post_wait is not None else 90),
            bmc_ip=bmc_ip, bmc_user=bmc_user, bmc_pass=bmc_pass,
            after_flash=True,
        )
    except IterationFailure as e:
        logger.error("Reboot/wait OS after flashing failed: %s", e)
        return False
    logger.info("Reboot target device succeed.")

    try:
        verify_ok = _verify_flashed_versions(
            logger, ip, username, password, uart_pairs, release, diag_bin=diag_bin,
        )
    except Exception as e:
        logger.error("Firmware version verification error: %s", e)
        return False
    if not verify_ok:
        logger.error("Firmware version verification failed after flashing.")
        return False
    logger.info("Firmware version verification succeed.")
    return True

def main():
    parser = argparse.ArgumentParser(description="flash firmware")
    parser.add_argument("host", nargs='?')
    parser.add_argument("username", nargs='?')
    parser.add_argument("password", nargs='?')
    parser.add_argument("bmc_ip", nargs='?', default=None, help="BMC IP（烧录后拉起 OS 优先用）")
    parser.add_argument("bmc_user", nargs='?', default=None)
    parser.add_argument("bmc_pass", nargs='?', default=None)
    parser.add_argument("--tool", default=None, help="diagnostics 包名(配置默认)或 DUT 上二进制绝对路径，如 /opt/.../diagnostics")
    parser.add_argument("--uart1", default=None, help="可选覆盖 sw-0；默认按 Switch ID 自动映射")
    parser.add_argument("--uart2", default=None, help="可选覆盖 sw-1；默认按 Switch ID 自动映射")
    parser.add_argument("--uart3", default=None, help="可选覆盖 sw-2；默认按 Switch ID 自动映射")
    parser.add_argument("--uart4", default=None, help="可选覆盖 sw-3；默认按 Switch ID 自动映射")
    parser.add_argument("--git-or-svn", default=None)
    try:
        from comm.cli_options import _FW_CATALOG_HINT
        _plat_help = "平台（提示：%s）" % _FW_CATALOG_HINT
        _proj_help = "项目，需与 --platform 对应（提示：%s）" % _FW_CATALOG_HINT
    except Exception:
        _plat_help = "平台，见 comm/config/fw_products.yaml"
        _proj_help = "项目，见 comm/config/fw_products.yaml"
    parser.add_argument("--platform", default='yunxi', help=_plat_help)
    parser.add_argument("--projectname", default='yunduv', help=_proj_help)
    parser.add_argument(
        "--cfg", default="cfg1",
        help="多配置时选 cfgN（默认 cfg1，可 cfg0/cfg1/cfg2/…）；包内仅一种配置则忽略",
    )
    parser.add_argument("--release", default='release', help="版本目录：release 或 debug")
    parser.add_argument(
        "--fw-branch", default="master",
        help="git 编译前切换分支短名（默认 master → remotes/origin/master；不存在则编译前报错）",
    )
    parser.add_argument(
        "--fw-tar", default=None, type=str,
        help="本地固件压缩包(.tar.gz/.zip)，解压后上传 all_image*.bin 到待测机",
    )
    parser.add_argument(
        "--fw-image-path1", default=None, type=str,
        help="第1路(sw-0)：本机 .bin / 压缩包，或 DUT 绝对路径",
    )
    parser.add_argument(
        "--fw-image-path2", default=None, type=str,
        help="第2路(sw-1)：本机 .bin / 压缩包，或 DUT 绝对路径",
    )
    parser.add_argument(
        "--fw-image-path3", default=None, type=str,
        help="第3路(sw-2)：本机 .bin / 压缩包，或 DUT 绝对路径",
    )
    parser.add_argument(
        "--fw-image-path4", default=None, type=str,
        help="第4路(sw-3)：本机 .bin / 压缩包，或 DUT 绝对路径",
    )
    parser.add_argument("--flash-timeout", type=int, default=1800, help="单路烧录超时秒数")
    parser.add_argument(
        "--compile-timeout", type=int, default=None,
        help="编译机 clone/build/pack SSH 超时秒数（默认 lab_config.yaml compile_cmd_timeout=1800）",
    )
    parser.add_argument("--config", default='comm/config/lab_config.yaml', type=str)

    args = parser.parse_args()
    if not all([args.host, args.username, args.password]):
        raise RuntimeError("flash mode requires host/username/password")

    # Per-run folder like reboottest: artifacts/logs/flashfw/flashfw_<host>_<timestamp>/
    ts = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    host_tag = str(args.host).replace(":", "_").replace("/", "_")
    run_sub = "flashfw_%s_%s" % (host_tag, ts)
    # log_name fixed (like reboottest); run timestamp only in sub_dir / .log file name
    logger = setup_logger(
        log_name="flashfw",
        sub_dir=run_sub,
        log_dir=os.path.join(get_logs_dir(), "flashfw"),
    )
    try:
        from stress.reboottest.logs import log_run_header

        def _argv_has(*flags):
            argv = sys.argv[1:]
            for flag in flags:
                if flag in argv:
                    return True
                prefix = flag + "="
                if any(a.startswith(prefix) for a in argv):
                    return True
            return False

        header_kw = dict(
            host=args.host,
            diag_tools=args.tool,
            fw_tar=args.fw_tar,
            fw_image_path1=args.fw_image_path1,
            fw_image_path2=args.fw_image_path2,
            fw_image_path3=args.fw_image_path3,
            fw_image_path4=args.fw_image_path4,
            uart1=args.uart1,
            uart2=args.uart2,
            uart3=args.uart3,
            uart4=args.uart4,
            release=args.release,
            flash_timeout=args.flash_timeout,
            compile_timeout=args.compile_timeout,
            git_or_svn=args.git_or_svn,
            fw_branch=args.fw_branch,
            log_dir=get_log_dir(logger),
        )
        # platform/projectname/cfg: only when explicitly passed on CLI
        if _argv_has("--platform"):
            header_kw["platform"] = args.platform
        if _argv_has("--projectname"):
            header_kw["projectname"] = args.projectname
        if _argv_has("--cfg"):
            header_kw["cfg"] = args.cfg
        log_run_header(
            logger,
            title="flashfw_main start (flash only: upload → uart flash → reboot → version check)",
            banner="flashfw start",
            **header_kw,
        )
    except Exception:
        logger.info("[flashfw_main] log directory: %s", get_log_dir(logger))

    ok = flashfw_main(
        logger=logger,
        ip=args.host,
        username=args.username,
        password=args.password,
        fw_image_path1=args.fw_image_path1,
        fw_image_path2=args.fw_image_path2,
        fw_image_path3=args.fw_image_path3,
        fw_image_path4=args.fw_image_path4,
        fw_tar=args.fw_tar,
        git_or_svn=args.git_or_svn,
        projectname=args.projectname,
        platform=args.platform,
        uart1=args.uart1,
        uart2=args.uart2,
        uart3=args.uart3,
        uart4=args.uart4,
        cfg=args.cfg,
        release=args.release,
        config=args.config,
        tool=args.tool,
        flash_timeout=args.flash_timeout,
        compile_timeout=args.compile_timeout,
        fw_branch=args.fw_branch,
        bmc_ip=args.bmc_ip,
        bmc_user=args.bmc_user,
        bmc_pass=args.bmc_pass,
    )
    sys.exit(0 if ok else 1)


if __name__ == '__main__':
    main()
