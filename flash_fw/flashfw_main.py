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

# 固件归档识别 + MD5 校验（已抽出；此处再导出，调用点不变）。
# flashfw_main 既作包导入，也可 `python3 flash_fw/flashfw_main.py` 直跑。
try:
    from .fw_md5 import *  # noqa: F401,F403
except ImportError:
    from fw_md5 import *  # noqa: F401,F403

# 镜像内嵌版本读取/解析（已抽出；此处再导出，调用点不变）。
try:
    from .fw_version import *  # noqa: F401,F403
except ImportError:
    from fw_version import *  # noqa: F401,F403

# 固件镜像发现与 cfg 选择（已抽出；此处再导出，调用点不变）。
try:
    from .fw_image_select import *  # noqa: F401,F403
except ImportError:
    from fw_image_select import *  # noqa: F401,F403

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
    try:
        from comm.logger import run_stamp
        ts = run_stamp()
    except Exception:
        ts = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    return "%s_%s_%s" % (ts, os.getpid(), uuid.uuid4().hex[:8])


def _fw_local_run_dir(run_id=None):
    """Local per-run dir: artifacts/build/runs/<run_id>/."""
    rid = run_id or _make_fw_run_id()
    return rid, get_fw_run_dir(rid)


def _set_fw_latest(run_id):
    """Point artifacts/build/latest → runs/<run_id> for local retention."""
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
    """Resolve this-run firmware tar: latest/output.tar.gz, else build output.tar.gz.

    Do not scan artifacts/build/runs/* by mtime. A leftover newer run must not
    replace latest, and a missing latest must not pick a historical run.
    """
    latest = get_fw_latest_dir()
    candidates = [
        os.path.join(latest, "output.tar.gz"),
        _build_path("output.tar.gz"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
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
    # svn log -v 会列出该提交里的全部路径。只收本产品目录，避免 /yunduv/ 命中其它平台或 ASIC 包。
    svn_marker = "/" + svn_path.strip("/") + "/"
    update_files = [
        i.strip().split()[-1]
        for i in msg.split("\n")
        if i.strip().startswith("A") and svn_marker in i.strip() and path_filter in i.strip()
    ]
    if not update_files:
        logger.error("Check svn update failed. No new file updated under %s", full_url)
        update_files = []
    logger.info("Check svn update succeed. New file updated: %s", update_files)
    return True, update_files

def select_latest_svn_archive(logger, platform, projectname, release):
    """Pick the newest archive currently in the product SVN directory."""
    try:
        from .inband_flash import list_svn_archives, pick_latest_svn_rel
    except ImportError:
        from inband_flash import list_svn_archives, pick_latest_svn_rel
    listed = list_svn_archives(logger, platform, projectname, release)
    if not listed:
        raise RuntimeError(
            "no svn firmware archives for %s/%s/%s" % (platform, projectname, release)
        )
    chosen = pick_latest_svn_rel(logger, listed)
    logger.info("[fw-svn] selected latest archive: %s", chosen)
    return chosen


def get_fw_image_from_svn(update_files, logger, ip, username, password, projectname='', platform='', cfg='', release='debug'):
    """Fetch the latest product SVN firmware into an isolated local run dir, then upload to DUT.

    ``update_files`` is kept for the existing call signature. Selection uses the
    product directory listing, not the last svn-log additions: those can include
    older packages, and processing them in log order leaves the oldest image.
    """
    run_id, run_dir = _fw_local_run_dir()
    svn_dir = ensure_dir(os.path.join(run_dir, "svn"))
    extract_dir = os.path.join(run_dir, "output")
    logger.info("[fw-svn] run_id=%s local=%s", run_id, run_dir)
    chosen = select_latest_svn_archive(logger, platform, projectname, release)
    if update_files:
        logger.info("[fw-svn] svn log additions ignored for selection: %s", update_files)
    update_files = [chosen]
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

        verify_fw_md5(
            logger, extract_dir, required=md5_required_for_release(release),
        )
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

def upload_fw(logger, ip, username, password, platform='yunxi', cfg='cfg1', fw_tar=None, run_dir=None, release='release'):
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
        raise RuntimeError(
            "firmware archive is required; leftover artifacts/build/latest is not a flash source"
        )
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
    # 查找all_image文件。zip 不能走 tar xf；解压失败必须停，不能沿用旧目录。
    callcmd(
        logger,
        "rm -rf %s; mkdir -p %s" % (shlex.quote(extract_dir), shlex.quote(extract_dir)),
    )
    lower = fw_tar.lower()
    if lower.endswith(".zip"):
        ret, msg = callcmd(
            logger,
            "unzip -oq %s -d %s" % (shlex.quote(fw_tar), shlex.quote(extract_dir)),
        )
    else:
        ret, msg = callcmd(
            logger,
            "tar xf %s -C %s" % (shlex.quote(fw_tar), shlex.quote(extract_dir)),
        )
    if not ret:
        raise RuntimeError("extract firmware archive failed: %s (%s)" % (fw_tar, msg))
    # release 包必须有 md5.txt；debug 缺清单只警告。有清单时仍逐文件核对。
    verify_fw_md5(
        logger, extract_dir, required=md5_required_for_release(release),
    )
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

def _parallel_queue_rc(q):
    """A crashed flash worker may exit without putting a return code.

    ``Queue.get()`` would then wait forever. Missing code is a failure.
    """
    try:
        return int(q.get(timeout=10))
    except Exception:
        return 1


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
                    return_sum += _parallel_queue_rc(q)
            else:
                return_sum += _parallel_queue_rc(q)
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


def _pair_diag_index(pair, fallback=0):
    """diagnostics ``-i`` is the inventory Index, not Switch ID.

    Dual-die boards can share one Switch ID. Using that ID as ``-i`` checks
    the same chip twice and can miss the other die.
    """
    if pair and len(pair) >= 4 and pair[3] is not None and str(pair[3]).strip() != "":
        try:
            return int(pair[3])
        except (TypeError, ValueError):
            pass
    try:
        return int(fallback)
    except (TypeError, ValueError):
        return 0


def _uart_pair(port, image, sid, diag_index=None, board=None):
    """UART pair. ``diag_index`` is diagnostics --list Index when known.

    ``board`` is the log name. Dual-die boards can share one Switch ID, so the
    flash command must not rebuild the name from that ID alone.
    """
    board = str(board).strip() if board else ""
    if diag_index is None:
        if board:
            return (port, image, sid, None, board)
        return (port, image, sid)
    try:
        idx = int(diag_index)
    except (TypeError, ValueError):
        if board:
            return (port, image, sid, None, board)
        return (port, image, sid)
    if board:
        return (port, image, sid, idx, board)
    return (port, image, sid, idx)


def _flash_board_name(pair, fallback_index, sid_counts):
    """Board name used for the DUT flash log. Prefer the name chosen at pairing."""
    if pair and len(pair) >= 5 and str(pair[4] or "").strip():
        return str(pair[4]).strip()
    _uart, _image, sid = _pair_uart_image(pair)
    return _board_tag(
        sid,
        fallback_index=_pair_diag_index(pair, fallback_index),
        sid_counts=sid_counts,
    )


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
    m = re.search(r"(?:^|[_/-])sw(\d+)(?:[_./-]|$)", text, re.I)
    if m:
        return int(m.group(1))
    m = re.search(r"switch[_-]?(\d+)", text, re.I)
    if m:
        return int(m.group(1))
    return None


def _flash_in_workflow():
    """True only inside a workflow step. Standalone flashfw_main has no step id."""
    return bool((os.environ.get("WORKFLOW_STEP_ID") or "").strip())


def _uart_scan_known(map_detail):
    """False when the UART scan itself failed, so absence of serial is unknown."""
    detail = map_detail or {}
    if detail.get("skipped"):
        return False
    payload = detail.get("payload")
    return isinstance(payload, dict)


def _no_serial_devices(map_detail):
    """True only when the scan completed and found no ttyUSB/ttyACM devices."""
    if not _uart_scan_known(map_detail):
        return False
    from stress.reboottest.runner import _serial_present
    return not _serial_present(map_detail)


def _skip_outband_flash_without_serial(logger, ip, username, password, diag_bin, uart_args):
    """No serial device: out-of-band flash cannot run, mark skip.

    A failed scan is not treated as 'no serial'. Explicit --uart paths are
    still attempted.
    """
    if any(str(u).strip() for u in (uart_args or []) if u):
        return False
    from stress.reboottest.remote_checks import resolve_uart_map

    _u0, _u1, _u2, _u3, detail = resolve_uart_map(
        logger, ip, username, password, connect_timeout=30,
        diag_tool_name=diag_bin, cmd_timeout=40, prefer_snapshot=False,
    )
    if not _no_serial_devices(detail):
        return False
    logger.warning(
        "[flash] no serial device on DUT; skip out-of-band flash"
    )
    return True


def _live_serial_ports(map_detail):
    """Ports whose serial devinfo actually answered. Mapped leftovers do not count."""
    payload = (map_detail or {}).get("payload") or {}
    ports = []
    for probe in payload.get("probes") or []:
        port = probe.get("port")
        if probe.get("ok") and port and port not in ports:
            ports.append(port)
    return ports


def _live_serial_probes(map_detail):
    payload = (map_detail or {}).get("payload") or {}
    probes = []
    seen = set()
    for probe in payload.get("probes") or []:
        port = probe.get("port")
        if probe.get("ok") and port and port not in seen:
            seen.add(port)
            probes.append(probe)
    return probes


def _require_serial_covers_inband(logger, serial_count, switch_count):
    """Stop before flash when serial sees fewer switches than in-band --list."""
    logger.info(
        "[flash] count check: serial=%s inband=%s",
        serial_count, switch_count,
    )
    if int(serial_count) < int(switch_count):
        raise RuntimeError(
            "serial UART count (%s) < in-band switch count (%s); "
            "serial abnormal, stop flash"
            % (serial_count, switch_count)
        )


def _check_flash_switch_counts(logger, serial_count, switch_count, workflow=False):
    """Standalone allows in-band <= UART. Workflow requires both sides equal.

    UART < in-band is always a serial fault. Workflow also stops when in-band
    sees fewer switches than UART, because the post-flash switchinfo baseline
    needs every switch visible in-band.
    """
    serial_count = int(serial_count)
    switch_count = int(switch_count)
    _require_serial_covers_inband(logger, serial_count, switch_count)
    if workflow:
        if switch_count <= 0 or switch_count != serial_count:
            raise RuntimeError(
                "workflow flash requires in-band switches normal: "
                "inband=%s serial=%s; stop so baseline is not taken from a partial view"
                % (switch_count, serial_count)
            )
        logger.info("[flash] workflow count check: inband==serial=%s", serial_count)
        return serial_count
    if switch_count < serial_count:
        logger.warning(
            "[flash] standalone: inband=%s <= serial=%s; environment may be abnormal, "
            "flash the UART-visible switches",
            switch_count, serial_count,
        )
    return serial_count if switch_count < serial_count else switch_count


def _probe_sort_key(probe):
    try:
        sid = int(probe.get("switch_id"))
    except (TypeError, ValueError):
        sid = 99
    return (sid, str(probe.get("port") or ""))


def _unused_inventory_rows(rows, used_indexes):
    unused = []
    for row in rows or []:
        try:
            idx = int(row.get("index"))
        except (TypeError, ValueError):
            continue
        if idx not in used_indexes:
            unused.append(row)
    return unused


def _match_unused_inventory_row(probe, unused_rows):
    """Bind a leftover UART probe to one unused --list row.

    Order stays SID unique → usable SN → MEP. FW is not used here: leftover
    switches that inventory never listed have no Index, and a shared FW would
    bind the wrong die.
    """
    from comm.resolve_uart_map import _norm_bdf, _norm_sn, _sn_usable, inventory_row_as_sw

    probe = probe or {}
    unused = list(unused_rows or [])
    if not unused:
        return None

    def _unique(hits):
        return hits[0] if len(hits) == 1 else None

    sid = probe.get("switch_id")
    if sid is not None and str(sid).strip() != "":
        sid_hits = []
        for row in unused:
            try:
                if int(row.get("switch_id")) == int(sid):
                    sid_hits.append(row)
            except (TypeError, ValueError):
                continue
        hit = _unique(sid_hits)
        if hit is not None:
            return hit

    want_sn = _norm_sn(probe.get("sn"))
    if _sn_usable(want_sn):
        sn_hits = [
            row for row in unused
            if _norm_sn(inventory_row_as_sw(row).get("sn")) == want_sn
        ]
        hit = _unique(sn_hits)
        if hit is not None:
            return hit

    want_mep = _norm_bdf(probe.get("mep_bdf") or probe.get("pci_addr") or "")
    if want_mep:
        mep_hits = [
            row for row in unused
            if _norm_bdf(inventory_row_as_sw(row).get("mep_bdf")) == want_mep
        ]
        hit = _unique(mep_hits)
        if hit is not None:
            return hit
    return None


def _post_flash_expected_sid(sid, image, sid_counts):
    """After flash, a shared pre-flash SID is not the expected Switch ID.

    The image name ``swN`` is the Switch ID that slice is meant to land on.
    A unique pre-flash SID stays the expected value.
    """
    img_sid = _image_switch_index(image)
    if img_sid is None or sid is None:
        return sid if img_sid is None else (sid if sid is not None else img_sid)
    try:
        shared = int((sid_counts or {}).get(str(int(sid)), 0) or 0) > 1
    except (TypeError, ValueError):
        shared = False
    if shared and int(sid) != int(img_sid):
        return img_sid
    return sid


def _explicit_diag_index(slot, rows):
    """diagnostics Index for explicit uart slot 0..

    No inventory: do not invent an Index. Check by Switch ID instead.
    Inventory present but this slot is missing: do not invent an Index.
    A guessed ``-i`` can PASS on another die that already has the target firmware.
    """
    rows = list(rows or [])
    if not rows:
        return None
    for row in rows:
        try:
            if int(row.get("index")) == int(slot):
                return int(row.get("index"))
        except (TypeError, ValueError):
            continue
    return None


def _append_standalone_uart_pairs(logger, pairs, images, map_detail, sid_counts, inventory_rows=None):
    """Standalone only: flash UART switches that in-band inventory did not list."""
    used_ports = set()
    for pair in pairs or []:
        uart, _image, _sid = _pair_uart_image(pair)
        if uart:
            used_ports.add(uart)
    leftovers = [
        p for p in _live_serial_probes(map_detail)
        if p.get("port") not in used_ports
    ]
    leftovers.sort(key=_probe_sort_key)
    images = list(images or [])
    out = list(pairs or [])
    for probe in leftovers:
        port = probe.get("port")
        sid = probe.get("switch_id")
        img = None
        if sid is not None:
            for cand in images:
                want = _image_switch_index(cand)
                if want is not None and int(want) == int(sid):
                    img = cand
                    break
        if img is None:
            shared = [cand for cand in images if _image_switch_index(cand) is None]
            if len(set(shared)) == 1:
                img = shared[0]
        if not img:
            raise RuntimeError(
                "standalone UART %s sid=%s has no firmware image" % (port, sid)
            )
        used_indexes = set()
        for pair in out:
            idx = _pair_diag_index(pair, -1)
            if idx >= 0:
                used_indexes.add(idx)
        row = _match_unused_inventory_row(
            probe, _unused_inventory_rows(inventory_rows, used_indexes),
        )
        diag_index = None
        if row is not None:
            try:
                diag_index = int(row.get("index"))
            except (TypeError, ValueError):
                diag_index = None
        # Inventory never listed this UART switch: do not invent an Index.
        # A guessed -i can PASS on another die that already has the target FW.
        board = _board_tag(
            sid,
            fallback_index=diag_index if diag_index is not None else len(out),
            sid_counts=sid_counts,
            mep_bdf=probe.get("mep_bdf") or "",
        )
        out.append(_uart_pair(port, img, sid, diag_index, board=board))
        logger.info(
            "[flash] standalone pair board=%s uart=%s <-> image=%s idx=%s (inband missed this switch)",
            board,
            port, img, diag_index if diag_index is not None else "uart",
        )
    return out


def _build_auto_uart_pairs(
    logger, images, mapped_uarts, map_detail, switch_count, inventory_rows=None,
    workflow=False,
):
    """Pair images to UARTs；与 lane_margin 同源：选口 SID→SN→MEP→FW。

    mapped_uarts / map_detail come from reboottest.resolve_uart_map.
    inventory_rows: diagnostics --list 行（含 fw_version / pci_addr / index）。
    workflow: require in-band count == UART count. Standalone may flash by UART
    when in-band sees fewer switches.
    """
    from collections import Counter
    from comm.resolve_uart_map import (
        pick_uart_for_switch, board_label_for_switch, inventory_row_as_sw,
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

    # 带内清单缺失时，用串口实测 SID 判断能不能唯一命名。两片都报同一个 SID 时不能都叫 sw-0。
    if not rows:
        sid_counts = Counter(
            str(int(p.get("switch_id")))
            for p in ok_probes
            if p.get("switch_id") is not None
        )

    # 只统计串口 devinfo 真正应答的口。快照或映射残留不能把带外数量抬高。
    live_ports = _live_serial_ports(map_detail)
    uart_ok_count = len(live_ports)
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
    flash_count = _check_flash_switch_counts(
        logger, uart_ok_count, switch_count, workflow=workflow,
    )

    images = list(images or [])
    tagged = [(_image_switch_index(img) is not None) for img in images]
    if len(images) == 1 and not tagged[0] and int(flash_count) > 1:
        logger.info(
            "[flash] single shared all_image for %s switches; reuse same image",
            flash_count,
        )
        images = images * int(flash_count)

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
            # 文件名已经指定 swN，对不上就不要改绑到别的片。
            return None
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
            sid = _post_flash_expected_sid(sw.get("switch_id"), img, sid_counts)
            board = board_label_for_switch(sw, sid_counts)
            pairs.append(_uart_pair(port, img, sid, row.get("index"), board=board))
            logger.info(
                "[flash] pair board=%s uart=%s <-> image=%s (%s, idx=%s bdf=%s)",
                board, port, img, how, row.get("index"), sw.get("mep_bdf") or "-",
            )
        if pairs:
            if (not workflow) and uart_ok_count > len(pairs):
                pairs = _append_standalone_uart_pairs(
                    logger, pairs, images, map_detail, sid_counts,
                    inventory_rows=rows,
                )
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
        probe_sid = None
        if sid is None:
            # 同一份镜像可以刷到每一口，后面按空闲 probe 补齐。
            # 多份不同镜像又没有 swN 时，不能按串口顺序猜。
            continue
        matches = [
            c for c in (by_id_list.get(str(sid)) or [])
            if c not in used_ports
        ]
        if len(matches) > 1:
            # 烧录前两口可能都报同一个 SID。这里只在该 SID 的未用口里按顺序取，
            # 不跨到别的 Switch ID 上猜。
            logger.warning(
                "[flash] image sw%s matches %s UART ports with SID %s; use next unused",
                sid, len(matches), sid,
            )
        if matches:
            port = matches[0]
            probe_sid = sid
        if not port:
            # 文件名 swN 当前没有任何口报这个 SID 时，只在「剩下的口仍是共用旧 SID」
            # 这种烧录前异常环境里接到下一口。口已经能唯一识别时不跨片猜。
            remaining = sorted(
                [p for p in ok_probes if p["port"] not in used_ports],
                key=lambda x: (int(x["switch_id"]), str(x["port"])),
            )
            shared_left = bool(remaining)
            for probe in remaining:
                try:
                    if int(sid_counts.get(str(int(probe.get("switch_id"))), 0) or 0) <= 1:
                        shared_left = False
                        break
                except (TypeError, ValueError):
                    shared_left = False
                    break
            if shared_left:
                port = remaining[0]["port"]
                probe_sid = remaining[0].get("switch_id")
                sid = probe_sid
                logger.warning(
                    "[flash] image %s has no UART currently reporting sw%s; "
                    "remaining ports still share SID %s, use %s",
                    img, _image_switch_index(img), probe_sid, port,
                )
            else:
                raise RuntimeError(
                    "no UART currently reports Switch ID %s for image %s"
                    % (_image_switch_index(img), img)
                )
        used_ports.add(port)
        # 烧录前 SID 被多口共用时，这个 SID 不能当烧录后的期望值。
        # 文件名 swN 才是这份分片镜像要落到的 Switch ID。SID 唯一时仍用烧录前读到的值。
        expect_sid = _post_flash_expected_sid(sid, img, sid_counts)
        if expect_sid != sid:
            logger.warning(
                "[flash] pre-flash sid=%s is shared; expect image sw%s after flash on %s",
                sid, expect_sid, port,
            )
            sid = expect_sid
        # No inventory: filename swN is Switch ID, not diagnostics Index.
        if sid_counts.get(str(sid), 0) > 1 or (
            probe_sid is not None and sid_counts.get(str(int(probe_sid)), 0) > 1
        ):
            board = "sw-i%s" % len(pairs)
        else:
            board = _board_tag(sid, fallback_index=len(pairs), sid_counts=sid_counts)
        # 没有带内 Index 时不按配对顺序猜 -i。烧录后按 Switch ID 判定。
        pairs.append(_uart_pair(port, img, sid, None, board=board))
        logger.info(
            "[flash] pair board=%s uart=%s <-> image=%s expect_sid=%s idx=none",
            board, port, img, sid,
        )

    unique_imgs = list(dict.fromkeys(images))
    if len(pairs) < int(flash_count) and len(unique_imgs) == 1:
        shared = unique_imgs[0]
        for p in sorted(ok_probes, key=lambda x: (int(x["switch_id"]), str(x["port"]))):
            if len(pairs) >= int(flash_count):
                break
            if p["port"] in used_ports:
                continue
            sid = p.get("switch_id")
            used_ports.add(p["port"])
            if sid is not None and sid_counts.get(str(int(sid)), 0) > 1:
                board = "sw-i%s" % len(pairs)
            else:
                board = _board_tag(
                    sid, fallback_index=len(pairs), sid_counts=sid_counts,
                    mep_bdf=p.get("mep_bdf") or "",
                )
            pairs.append(_uart_pair(p["port"], shared, sid, None, board=board))
            logger.info(
                "[flash] pair board=%s uart=%s <-> shared image=%s idx=none",
                board, p["port"], shared,
            )
    if images and len(pairs) < len(images):
        raise RuntimeError(
            "paired %s UART(s) for %s image(s); need swN in the image name "
            "or one shared image" % (len(pairs), len(images))
        )
    return pairs


def _auto_map_uart_pairs(logger, ip, username, password, images, diag_bin, cmd_timeout=40):
    """Reuse reboottest: collect_switch_inventory + resolve_uart_map, then pair images."""
    from stress.reboottest.runner import collect_switch_inventory
    from stress.reboottest.remote_checks import resolve_uart_map

    # 烧录前重新采带内清单和串口，避免沿用旧快照把已掉的串口算进去。
    workflow = _flash_in_workflow()
    try:
        rows = collect_switch_inventory(
            logger, ip, username, password, diag_bin,
            cmd_timeout=90, retries=20, retry_delay=8, require_rows=True,
            prefer_snapshot=False,
        )
    except RuntimeError as e:
        if workflow:
            raise
        logger.warning(
            "[flash] standalone in-band inventory unavailable (%s); flash by UART",
            e,
        )
        rows = []
    switch_count = len(rows or [])
    logger.info(
        "[flash] in-band switch count=%s workflow=%s",
        switch_count, workflow,
    )

    uart_sw0, uart_sw1, uart_sw2, uart_sw3, detail = resolve_uart_map(
        logger, ip, username, password, connect_timeout=30, diag_tool_name=diag_bin,
        uart1=None, uart2=None, uart3=None, uart4=None, cmd_timeout=cmd_timeout,
        prefer_snapshot=False,
    )
    if (detail or {}).get("fallback") or (detail or {}).get("skipped"):
        raise RuntimeError("uart auto-map failed: %s" % detail)
    return _build_auto_uart_pairs(
        logger, images,
        (uart_sw0, uart_sw1, uart_sw2, uart_sw3),
        detail, switch_count,
        inventory_rows=rows,
        workflow=workflow,
    )


def _extract_fw_archive(logger, archive_path, platform='yunxi', cfg='cfg1', run_dir=None, release='release'):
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
    kind = release_for_local_archive(archive_path, release, logger)
    verify_fw_md5(
        logger, extract_dir, required=md5_required_for_release(kind),
    )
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
    platform='yunxi', cfg='cfg1', release='release',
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
                    release=release,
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
    烧录前重新统计带内 diagnostics --list 与串口 devinfo 应答数。
    串口少于带内时按串口异常停止。
    单独烧录允许带内数量少于或等于串口数，并按串口烧录。
    workflow 要求带内 Switch 正常且数量与串口一致，当前配置才能作为后续基线。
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
    workflow = _flash_in_workflow()

    if manual and len(manual) >= len(images):
        # Explicit override: uart1↔image0/sw-0 ... uart4↔image3/sw-3
        from stress.reboottest.runner import collect_switch_inventory

        try:
            rows = collect_switch_inventory(
                logger, ip, username, password, tool_bin,
                cmd_timeout=90, retries=20, retry_delay=8, require_rows=True,
                prefer_snapshot=False,
            )
        except RuntimeError as e:
            if workflow:
                logger.error("%s", e)
                return False, []
            logger.warning(
                "[flash] standalone in-band inventory unavailable (%s); use explicit UART",
                e,
            )
            rows = []
        try:
            _check_flash_switch_counts(
                logger, len(manual), len(rows or []), workflow=workflow,
            )
        except RuntimeError as e:
            logger.error("%s", e)
            return False, []
        if (
            (not workflow)
            and len(images) == 1
            and _image_switch_index(images[0]) is None
            and len(manual) > len(images)
        ):
            logger.info(
                "[flash] standalone explicit UART: reuse shared image for %s ports",
                len(manual),
            )
            images = list(images) * len(manual)
        for i, img in enumerate(images):
            if i >= len(ordered_uarts) or not ordered_uarts[i]:
                logger.error("uart/image count mismatch for explicit uart override")
                return False, []
            want_sid = _image_switch_index(img)
            sid = want_sid if want_sid is not None else i
            # Explicit uart1.. are slots 0... Switch ID is not diagnostics Index.
            diag_index = _explicit_diag_index(i, rows)
            for row in rows or []:
                try:
                    if int(row.get("index")) == int(i):
                        if want_sid is None and row.get("switch_id") is not None:
                            sid = row.get("switch_id")
                        break
                except (TypeError, ValueError):
                    continue
            mep = ""
            for row in rows or []:
                try:
                    if int(row.get("index")) == int(diag_index if diag_index is not None else i):
                        mep = row.get("pci_addr") or row.get("mep_bdf") or ""
                        break
                except (TypeError, ValueError):
                    continue
            from collections import Counter
            sid_counts = Counter(
                str(row.get("switch_id")) for row in (rows or [])
                if row.get("switch_id") is not None
            )
            board = _board_tag(
                sid, fallback_index=diag_index if diag_index is not None else i,
                sid_counts=sid_counts, mep_bdf=mep,
            )
            uart_pairs.append(_uart_pair(ordered_uarts[i], img, sid, diag_index, board=board))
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
    from collections import Counter
    sid_counts = Counter(
        str(sid) for sid in (
            _pair_uart_image(pair)[2] for pair in uart_pairs
        ) if sid is not None
    )
    for idx, pair in enumerate(uart_pairs):
        uart, fw_image, sid = _pair_uart_image(pair)
        board = _flash_board_name(pair, idx, sid_counts)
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


def _switch_info_from_devinfo(text):
    """Successful switch info needs both FW Version and Switch ID.

    diagnostics may exit 0 and still print Discovery failed. SN is often
    all zeros in-band, so SN is recorded when present and is not required.
    """
    from comm.resolve_uart_map import parse_devinfo

    raw = (text or "").replace("\x00", "")
    sid, sn, fw = parse_devinfo(raw)
    if not fw or sid is None:
        return None
    return {"fw": fw, "switch_id": sid, "sn": sn}


def _switch_id_matches(got_sid, expected_sid):
    if expected_sid is None or str(expected_sid).strip() == "":
        return True
    if got_sid is None or str(got_sid).strip() == "":
        return False
    return str(got_sid).strip() == str(expected_sid).strip()


def check_fw_version(
    logger, ip, username, password, image_path, release='debug', index=0,
    diag_bin=None, expected_sid=None,
):
    info = read_cur_switch_info(logger, ip, username, password, index, diag_bin=diag_bin)
    cur_version = info["fw"]
    got_sid = info.get("switch_id")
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
        "Current device firmware version is %s, switch id is %s, expected version is %s (core=%s, source=%s)",
        cur_version, got_sid, expected, exp_core, src,
    )
    if not _switch_id_matches(got_sid, expected_sid):
        logger.error(
            "Switch ID is not same as target device. got=%s expected=%s",
            got_sid, expected_sid,
        )
        return False
    if release == 'debug':
        ok = bool(exp_core) and (exp_core in str(cur_version) or exp_core == cur_core)
    else:
        ok = bool(exp_core) and cur_core.strip() == exp_core
    if ok:
        logger.info("Firmware version is same as target device.")
        return True
    logger.error("Firmware version is not same as target device.")
    return False


def _fw_version_matches(cur_version, expected, release):
    exp_core = expected
    m = re.search(r"(\d+\.\d+\.\d+\.\d+)", str(expected or ""))
    if m:
        exp_core = m.group(1)
    cur_core = cur_version
    m = re.search(r"(\d+\.\d+\.\d+\.\d+)", str(cur_version or ""))
    if m:
        cur_core = m.group(1)
    if release == "debug":
        return bool(exp_core) and (exp_core in str(cur_version) or exp_core == cur_core)
    return bool(exp_core) and str(cur_core).strip() == exp_core


def _uart_devinfo_version(logger, ip, username, password, uart, diag_bin):
    """Read FW version over UART after reboot. Returns (fw, sid, sn) or Nones."""
    from stress.reboottest.utils import remote_capture_output
    from comm.resolve_uart_map import parse_devinfo

    tool = str(diag_bin or "").strip()
    if not tool or not uart:
        return None, None, None
    cmd = "%s -uart %s --baudrate 230400 devinfo" % (
        shlex.quote(tool), shlex.quote(str(uart)),
    )
    rc, out, err = remote_capture_output(
        logger, ip, username, password, cmd, timeout=40,
    )
    text = (out or "") + ("\n" + err if err else "")
    sid, sn, fw = parse_devinfo(text)
    if rc != 0 and not fw:
        logger.warning("[flash] uart version read failed uart=%s rc=%s", uart, rc)
        return None, sid, sn
    return fw, sid, sn


def _check_fw_version_via_uart(
    logger, ip, username, password, image, uart, sid, release, diag_bin,
    board=None,
):
    """Standalone fallback when in-band cannot see the flashed switch."""
    from stress.reboottest.remote_checks import resolve_uart_map

    uart_sw0, uart_sw1, uart_sw2, uart_sw3, detail = resolve_uart_map(
        logger, ip, username, password, connect_timeout=30,
        diag_tool_name=diag_bin, cmd_timeout=40, prefer_snapshot=False,
    )
    probes = _live_serial_probes(detail)
    port = None
    # 没有 Index 时按 Switch ID 判定。SID 唯一就可以跟到重启后的新串口。
    # 同 SID 多口时 Switch ID 判不了，只留在烧录时的那个口上，避免读到另一片。
    hits = []
    if sid is not None:
        hits = [p for p in probes if str(p.get("switch_id")) == str(sid)]
    if len(hits) == 1:
        port = hits[0].get("port")
        if uart and port != uart:
            logger.info(
                "[flash] no index; switch id %s moved from %s to %s",
                sid, uart, port,
            )
    elif len(hits) > 1:
        for probe in probes:
            if probe.get("port") == uart and probe.get("ok"):
                port = uart
                break
        if not port:
            logger.error(
                "[flash] switch id %s is shared and flashed uart %s is gone",
                sid, uart,
            )
            return False
    else:
        for probe in probes:
            if probe.get("port") != uart:
                continue
            if probe.get("ok"):
                port = uart
            break
    if not port:
        logger.error(
            "[flash] standalone uart version check: no unique port for uart=%s sid=%s",
            uart, sid,
        )
        return False
    fw, got_sid, _sn = _uart_devinfo_version(
        logger, ip, username, password, port, diag_bin,
    )
    expected, src = _read_version_from_image(logger, image, ip, username, password)
    if not expected:
        basename = _image_basename(image)
        expected = _extract_expected_version(basename, release)
        src = "filename:%s" % basename
    logger.info(
        "[flash] standalone uart version board=%s uart=%s sid=%s fw=%s expected=%s (%s)",
        board or _board_tag(sid if sid is not None else got_sid),
        port, got_sid, fw, expected, src,
    )
    if not fw or got_sid is None:
        logger.error(
            "[flash] switch info unavailable uart=%s sid=%s fw=%s",
            port, got_sid, fw,
        )
        return False
    if not _switch_id_matches(got_sid, sid):
        logger.error(
            "Switch ID is not same as target device. uart=%s got=%s expected=%s",
            port, got_sid, sid,
        )
        return False
    if _fw_version_matches(fw, expected, release):
        logger.info("Firmware version is same as target device.")
        return True
    logger.error("Firmware version is not same as target device.")
    return False


def _verify_flashed_versions(
    logger, ip, username, password, uart_pairs, release, diag_bin=None, workflow=False,
):
    """Verify FW version per flashed image; expected version from image@0x1000."""
    from collections import Counter
    sid_counts = Counter(
        str(sid) for _uart, _image, sid in (
            _pair_uart_image(pair) for pair in (uart_pairs or [])
        ) if sid is not None
    )
    for index, pair in enumerate(uart_pairs or []):
        uart, image, sid = _pair_uart_image(pair)
        # diagnostics -i follows --list Index. Switch ID is not that index
        # when two dies share a SID, or when SID and Index differ.
        has_index = (
            pair and len(pair) >= 4 and pair[3] is not None and str(pair[3]).strip() != ""
        )
        if not has_index:
            if workflow:
                logger.error("[flash] workflow pair has no diagnostics Index: %s", pair)
                return False
            logger.warning(
                "[flash] no diagnostics Index for uart=%s; standalone check uses switch id %s",
                uart, sid,
            )
            ok = _check_fw_version_via_uart(
                logger, ip, username, password, image, uart, sid, release, diag_bin,
                board=_flash_board_name(pair, index, sid_counts),
            )
            if not ok:
                return False
            continue
        dev_index = _pair_diag_index(pair, index)
        logger.info(
            "[flash] verify board=%s image=%s diag_index=%s",
            _flash_board_name(pair, index, sid_counts),
            image, dev_index,
        )
        try:
            ok = check_fw_version(
                logger, ip, username, password, image,
                release=release, index=dev_index, diag_bin=diag_bin,
                expected_sid=sid,
            )
        except Exception as e:
            if workflow:
                raise
            # This switch was visible in-band before flash. A UART version
            # match cannot replace a failed switch-info read.
            logger.error(
                "[flash] switch info unavailable board=%s diag_index=%s (%s)",
                _flash_board_name(pair, index, sid_counts), dev_index, e,
            )
            return False
        if not ok:
            return False
    return True


def read_cur_switch_info(logger, ip, username, password, index=0, diag_bin=None):
    """Read in-band switch info. FW Version and Switch ID must both be present."""
    from stress.reboottest.remote_checks import resolve_diag_bin
    from stress.reboottest.utils import remote_capture_output

    tool = resolve_diag_bin(diag_bin or diagnostics_tools)
    if not tool:
        raise Exception("diagnostics tool not configured for version check")
    if tool.startswith("/"):
        remote_cmd = "%s -i %s devinfo" % (shlex.quote(tool), int(index))
    else:
        remote_cmd = "cd %s && ./diagnostics -i %s devinfo" % (
            shlex.quote(str(diagnostics_tools)), int(index),
        )
    local_devinfo = _run_path(logger, "devinfo_i%s.txt" % int(index))
    last = ""
    attempts = 5
    for attempt in range(1, attempts + 1):
        rc, out, err = remote_capture_output(
            logger, ip, username, password, remote_cmd, timeout=40,
        )
        text = (out or "") + ("\n" + err if err else "")
        last = text.strip().replace("\x00", "")
        try:
            with open(local_devinfo, "w", encoding="utf-8", errors="replace") as fh:
                fh.write(text)
        except OSError as exc:
            logger.warning("[flash] save devinfo failed: %s", exc)
        info = _switch_info_from_devinfo(text)
        if info and int(rc or 0) == 0:
            logger.info(
                "Get current device info succeed. index=%s switch_id=%s fw=%s",
                int(index), info["switch_id"], info["fw"],
            )
            return info
        logger.warning(
            "[flash] switch info unavailable index=%s attempt=%s/%s rc=%s: %s",
            int(index), attempt, attempts, rc, (last or "empty")[:180],
        )
        if attempt < attempts:
            time.sleep(5)
    raise Exception("Get current device info failed.")


def get_cur_devinfo(logger, ip, username, password, index=0, diag_bin=None):
    """获取当前设备固件版本。Switch 信息读失败时抛错，不能只凭版本号。"""
    info = read_cur_switch_info(
        logger, ip, username, password, index, diag_bin=diag_bin,
    )
    return info["fw"]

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

    if _skip_outband_flash_without_serial(
        logger, ip, username, password, diag_bin, (uart1, uart2, uart3, uart4),
    ):
        return "skip"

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
            # 本地包未指定 --release 时按文件名判定；版本检查与 MD5 用同一结果。
            release = resolve_user_flash_release(release, user_inputs)
            logger.info("[flash] user package release=%s", release)
            all_images = _prepare_flash_images(
                logger, ip, username, password, user_inputs,
                platform=platform, cfg=cfg, release=release,
            )
        except Exception as e:
            logger.error("Prepare/upload user firmware failed: %s", e)
            return False
    else:
        if not normalize_release(release):
            release = "release"
        if git_or_svn == 'git':
            compiled_tar = get_fw_image_from_compile(
                projectname, platform, logger, release_type=release, branch=fw_branch or "master",
            )
            if not compiled_tar:
                logger.error("source compile fail.")
                return False
            all_images = upload_fw(logger, ip, username, password, platform=platform, cfg=cfg, fw_tar=compiled_tar, release=release)
        elif git_or_svn == 'svn':
            svn_ok, update_files = check_svn_update(
                logger, platform=platform, projectname=projectname, release=release,
            )
            if not svn_ok:
                logger.warning("Check svn update failed, still try the latest package in the product directory.")
            try:
                all_images = get_fw_image_from_svn(
                    update_files, logger, ip, username, password,
                    projectname=projectname, platform=platform, cfg=cfg, release=release,
                )
            except Exception as e:
                logger.error("Get fw image from svn failed: %s", e)
                return False
            if not all_images:
                logger.error("No svn fw image available for %s/%s/%s.", platform, projectname, release)
                return False
        else:
            logger.error(
                "firmware source required: pass --fw-tar/--fw-image-path, "
                "or --git-or-svn git|svn (got %r)",
                git_or_svn,
            )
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
            workflow=_flash_in_workflow(),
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
    parser.add_argument(
        "--release", default=None,
        help="release 或 debug。svn/git 省略时仍按 release；本地压缩包省略时按文件名判定",
    )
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
    from comm.logger import resolve_run_log_dirs, run_stamp

    ts = run_stamp()
    host_tag = str(args.host).replace(":", "_").replace("/", "_")
    run_sub = "flashfw_%s_%s" % (host_tag, ts)
    log_dir, sub_dir = resolve_run_log_dirs("flashfw", run_sub)
    logger = setup_logger(
        log_name="flashfw",
        sub_dir=sub_dir,
        log_dir=log_dir,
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
    skipped = ok == "skip"
    passed = ok is True
    try:
        from comm.entry_support import _emit_final_verdict
        _emit_final_verdict(
            logger,
            "flashfw_main",
            passed or skipped,
            skipped=skipped,
            lines=[
                "host: %s" % args.host,
                "flash: %s" % ("SKIPPED" if skipped else ("PASSED" if passed else "FAILED")),
                "log: %s" % (get_log_dir(logger) or ""),
            ],
            exit_code=0 if (passed or skipped) else 1,
            host=args.host,
        )
    except Exception as exc:
        logger.error("[flashfw_main] result.json not written: %s", exc)
        sys.exit(1)
    sys.exit(0 if ok in (True, "skip") else 1)


if __name__ == '__main__':
    main()
