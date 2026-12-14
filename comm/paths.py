import os


PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
ARTIFACTS_DIR = os.environ.get("REBOOT_ARTIFACTS_DIR", os.path.join(PROJECT_ROOT, "artifacts"))


def ensure_dir(path: str) -> str:
    os.makedirs(path, exist_ok=True)
    return path


def get_logs_dir() -> str:
    return ensure_dir(os.path.join(ARTIFACTS_DIR, "logs"))


def is_logs_category_root(path: str) -> bool:
    """True if ``path`` is ``artifacts/logs`` or ``artifacts/logs/<category>``.

    Parent-dir baseline reuse must stop at these roots so one run never picks up
    another day's or another entry's ``switchinfo_std.json`` / inventory.
    """
    if not path:
        return True
    logs = os.path.abspath(get_logs_dir())
    ap = os.path.abspath(path)
    if ap == logs:
        return True
    return os.path.dirname(ap) == logs


def get_build_dir() -> str:
    return ensure_dir(os.path.join(ARTIFACTS_DIR, "build"))


def get_fw_runs_dir() -> str:
    """Per-run firmware build/extract roots: artifacts/build/runs/<run_id>/."""
    return ensure_dir(os.path.join(get_build_dir(), "runs"))


def get_fw_run_dir(run_id: str) -> str:
    return ensure_dir(os.path.join(get_fw_runs_dir(), str(run_id)))


def get_fw_latest_dir() -> str:
    """Symlink/dir pointing at the last successful compile/svn extract."""
    return os.path.join(get_build_dir(), "latest")


def get_runtime_dir() -> str:
    return ensure_dir(os.path.join(ARTIFACTS_DIR, "runtime"))
