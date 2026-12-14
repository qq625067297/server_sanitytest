import logging
import os
import time

# Set by comm.workflow.run_workflow for the duration of a serial run.
WORKFLOW_RUN_DIR_ENV = "WORKFLOW_RUN_DIR"
WORKFLOW_STEP_ID_ENV = "WORKFLOW_STEP_ID"


def _safe_name(text: str, fallback: str = "step") -> str:
    s = "".join(c if c.isalnum() or c in "-_" else "_" for c in str(text or ""))
    return s.strip("_") or fallback


def run_stamp() -> str:
    """YYYYMMDDHHMMSS — 全工程目录/文件时间戳统一格式（禁止 %Y%m%d_%H%M%S）。"""
    from datetime import datetime
    return datetime.now().strftime("%Y%m%d%H%M%S")


def resolve_run_log_dirs(category: str, sub_dir: str):
    """Return ``(log_dir, sub_dir)`` for ``setup_logger``.

    - Inside workflow (``WORKFLOW_RUN_DIR`` set): all steps land under
      ``<WORKFLOW_RUN_DIR>/steps/<step_id|category>/`` so one run = one tree
      (pack / browse from the workflow folder alone).
    - Standalone CLI: ``artifacts/logs/<category>/<sub_dir>/``.
    """
    from comm.paths import get_logs_dir

    wf = (os.environ.get(WORKFLOW_RUN_DIR_ENV) or "").strip()
    if wf:
        step = (os.environ.get(WORKFLOW_STEP_ID_ENV) or "").strip()
        name = _safe_name(step or category or sub_dir)
        return os.path.join(os.path.abspath(wf), "steps"), name
    cat = _safe_name(category or "run", "run")
    return os.path.join(get_logs_dir(), cat), sub_dir


class logger:
    def __init__(self, log_name='protocol', sub_dir='enum', log_dir='protocol_logs'):
        self.logger = setup_logger(log_name, sub_dir, log_dir)


def setup_logger(log_name='protocol', sub_dir='enum', log_dir='protocol_logs'):
    """初始化日志配置并返回Logger对象。

    同一 ``log_name`` 再次调用时，会换成新的 run 目录 FileHandler
    （workflow 多 step 复用 flashfw/reboottest 等 logger 名时需要）。
    """
    full_log_dir = os.path.join(log_dir, sub_dir)
    os.makedirs(full_log_dir, exist_ok=True)
    log_file = os.path.join(
        full_log_dir,
        f"{log_name}_{time.strftime('%Y%m%d%H%M%S')}.log"
    )
    log_file_abs = os.path.abspath(log_file)
    logger = logging.getLogger(f"{log_name}")
    logger.setLevel(logging.DEBUG)

    formatter = logging.Formatter(
        '%(asctime)s - %(name)s - %(levelname)s - %(lineno)d - %(message)s'
    )

    has_stream = False
    has_this_file = False
    for h in list(logger.handlers):
        if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler):
            has_stream = True
            continue
        if isinstance(h, logging.FileHandler):
            cur = os.path.abspath(getattr(h, "baseFilename", "") or "")
            if cur == log_file_abs:
                has_this_file = True
            else:
                logger.removeHandler(h)
                try:
                    h.close()
                except Exception:
                    pass

    if not has_stream:
        ch = logging.StreamHandler()
        ch.setLevel(logging.DEBUG)
        ch.setFormatter(formatter)
        logger.addHandler(ch)

    if not has_this_file:
        fh = logging.FileHandler(log_file)
        fh.setLevel(logging.INFO)
        fh.setFormatter(formatter)
        logger.addHandler(fh)

    return logger


def get_log_file(logger):
    for h in logger.handlers:
        fn = getattr(h, "baseFilename", None)
        if fn:
            return fn
    return None


def get_log_dir(logger):
    for h in logger.handlers:
        fn = getattr(h, "baseFilename", None)
        if fn:
            return os.path.dirname(fn)
    return None
