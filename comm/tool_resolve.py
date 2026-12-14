#!/usr/bin/env python3
"""Unified tool resolve: short name → find binary → confirm executable.

Design:

* **Input**: short name (``diagnostics``, ``all_reduce_perf``, ``nvbandwidth``, …),
  path, or diagnostics package name. Prefer **names**, not machine-local paths.
* **Order**: explicit path → env → ``PATH``/which → **basename walk** → catalog globs
  (globs are optional acceleration only; layouts need not be enumerated).
* **Validate**: exists + executable bit; optional smoke (``--help`` / ``--list``).
* **Ambiguous**: fail with candidate list unless ``allow_ambiguous=True``.
* **Caveats**:
  1. Resolve on the host that runs the tool (controller vs DUT).
  2. Commands with args resolve the **binary token only**.
  3. Walk is limited-depth under common roots + unusual ``/`` top-level dirs (not full ``/``).
  4. diagnostics is a **package dir** containing ``./diagnostics``.
"""
from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple


# ---------------------------------------------------------------------------
# Catalog: short name → search recipe
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ToolSpec:
    name: str
    kind: str  # "exec" | "diag_pkg" | "dir_with"
    # basename of binary to execute / check
    binary: str
    env_keys: Tuple[str, ...] = ()
    globs: Tuple[str, ...] = ()
    # for kind=dir_with: look for directory containing this child binary
    child: str = ""
    smoke_args: Tuple[str, ...] = ()  # e.g. ("--help",) or ("--list",)


def _nccl_bin_globs(binary: str) -> Tuple[str, ...]:
    """build/ and non-build layouts under /opt, /, /home, /root, /usr/local."""
    return (
        "/opt/nccl-tests*/build/%s" % binary,
        "/opt/nccl-tests*/%s" % binary,
        "/opt/offline/software/nccl-tests*/build/%s" % binary,
        "/nccl-tests*/build/%s" % binary,
        "/nccl-tests*/%s" % binary,
        "/home/*/nccl-tests*/build/%s" % binary,
        "/home/*/nccl-tests*/%s" % binary,
        "/root/nccl-tests*/build/%s" % binary,
        "/root/nccl-tests*/%s" % binary,
        "/usr/local/nccl-tests*/build/%s" % binary,
        "/usr/local/nccl-tests*/%s" % binary,
    )


def _nccl_home_globs() -> Tuple[str, ...]:
    return (
        "/opt/nccl-tests*/build",
        "/opt/nccl-tests*",
        "/opt/offline/software/nccl-tests*/build",
        "/nccl-tests*/build",
        "/nccl-tests*",
        "/home/*/nccl-tests*/build",
        "/home/*/nccl-tests*",
        "/root/nccl-tests*/build",
        "/root/nccl-tests*",
        "/usr/local/nccl-tests*/build",
        "/usr/local/nccl-tests*",
    )


def _nvbandwidth_globs() -> Tuple[str, ...]:
    return (
        "/opt/nvbandwidth*/build/nvbandwidth",
        "/opt/nvbandwidth*/nvbandwidth",
        "/opt/offline/software/nvbandwidth*/build/nvbandwidth",
        "/nvbandwidth*/build/nvbandwidth",
        "/nvbandwidth*/nvbandwidth",
        "/home/*/nvbandwidth*/build/nvbandwidth",
        "/home/*/nvbandwidth*/nvbandwidth",
        "/root/nvbandwidth*/build/nvbandwidth",
        "/root/nvbandwidth*/nvbandwidth",
        "/usr/local/bin/nvbandwidth",
        "/usr/local/nvbandwidth*/build/nvbandwidth",
        "/usr/local/nvbandwidth*/nvbandwidth",
    )


CATALOG: Dict[str, ToolSpec] = {
    "diagnostics": ToolSpec(
        name="diagnostics",
        kind="diag_pkg",
        binary="diagnostics",
        env_keys=("DIAG_HOME", "DIAGNOSTICS_BIN", "DIAGNOSTICS_HOME"),
        globs=(
            "/home/diagnostics_*/diagnostics",
            "/opt/diagnostics_*/diagnostics",
            "/diagnostics_*/diagnostics",
            "/root/diagnostics_*/diagnostics",
        ),
        smoke_args=("--list",),
    ),
    "all_reduce_perf": ToolSpec(
        name="all_reduce_perf",
        kind="exec",
        binary="all_reduce_perf",
        env_keys=("NCCL_HOME", "ALL_REDUCE_PERF"),
        globs=_nccl_bin_globs("all_reduce_perf"),
    ),
    "all_gather_perf": ToolSpec(
        name="all_gather_perf",
        kind="exec",
        binary="all_gather_perf",
        env_keys=("NCCL_HOME",),
        globs=_nccl_bin_globs("all_gather_perf"),
    ),
    "alltoall_perf": ToolSpec(
        name="alltoall_perf",
        kind="exec",
        binary="alltoall_perf",
        env_keys=("NCCL_HOME",),
        globs=_nccl_bin_globs("alltoall_perf"),
    ),
    "sendrecv_perf": ToolSpec(
        name="sendrecv_perf",
        kind="exec",
        binary="sendrecv_perf",
        env_keys=("NCCL_HOME",),
        globs=_nccl_bin_globs("sendrecv_perf"),
    ),
    "nccl_home": ToolSpec(
        name="nccl_home",
        kind="dir_with",
        binary="all_reduce_perf",
        child="all_reduce_perf",
        env_keys=("NCCL_HOME",),
        globs=_nccl_home_globs(),
    ),
    "nvbandwidth": ToolSpec(
        name="nvbandwidth",
        kind="exec",
        binary="nvbandwidth",
        env_keys=("NVBANDWIDTH",),
        globs=_nvbandwidth_globs(),
    ),
    # Some trees keep the binary under Samples/...; others under build/Samples/...
    "p2pBandwidthLatencyTest": ToolSpec(
        name="p2pBandwidthLatencyTest",
        kind="exec",
        binary="p2pBandwidthLatencyTest",
        env_keys=("P2P_TEST",),
        globs=(
            "/opt/cuda-samples-*/Samples/5_Domain_Specific/p2pBandwidthLatencyTest/p2pBandwidthLatencyTest",
            "/opt/cuda-samples-*/build/Samples/5_Domain_Specific/p2pBandwidthLatencyTest/p2pBandwidthLatencyTest",
            "/cuda-samples-*/Samples/5_Domain_Specific/p2pBandwidthLatencyTest/p2pBandwidthLatencyTest",
            "/cuda-samples-*/build/Samples/5_Domain_Specific/p2pBandwidthLatencyTest/p2pBandwidthLatencyTest",
            "/home/*/cuda-samples-*/Samples/5_Domain_Specific/p2pBandwidthLatencyTest/p2pBandwidthLatencyTest",
            "/home/*/cuda-samples-*/build/Samples/5_Domain_Specific/p2pBandwidthLatencyTest/p2pBandwidthLatencyTest",
            "/home/*/cuda-samples-*/**/p2pBandwidthLatencyTest",
            "/root/cuda-samples-*/Samples/5_Domain_Specific/p2pBandwidthLatencyTest/p2pBandwidthLatencyTest",
            "/root/cuda-samples-*/build/**/p2pBandwidthLatencyTest",
            "/root/cuda-samples-*/**/p2pBandwidthLatencyTest",
        ),
    ),
    "p2p": ToolSpec(  # alias
        name="p2pBandwidthLatencyTest",
        kind="exec",
        binary="p2pBandwidthLatencyTest",
        env_keys=("P2P_TEST",),
        globs=(
            "/opt/cuda-samples-*/Samples/5_Domain_Specific/p2pBandwidthLatencyTest/p2pBandwidthLatencyTest",
            "/opt/cuda-samples-*/build/Samples/5_Domain_Specific/p2pBandwidthLatencyTest/p2pBandwidthLatencyTest",
            "/cuda-samples-*/Samples/5_Domain_Specific/p2pBandwidthLatencyTest/p2pBandwidthLatencyTest",
            "/cuda-samples-*/build/Samples/5_Domain_Specific/p2pBandwidthLatencyTest/p2pBandwidthLatencyTest",
            "/home/*/cuda-samples-*/Samples/5_Domain_Specific/p2pBandwidthLatencyTest/p2pBandwidthLatencyTest",
            "/home/*/cuda-samples-*/build/Samples/5_Domain_Specific/p2pBandwidthLatencyTest/p2pBandwidthLatencyTest",
            "/home/*/cuda-samples-*/**/p2pBandwidthLatencyTest",
            "/root/cuda-samples-*/Samples/5_Domain_Specific/p2pBandwidthLatencyTest/p2pBandwidthLatencyTest",
            "/root/cuda-samples-*/**/p2pBandwidthLatencyTest",
        ),
    ),
    "gpu_burn": ToolSpec(
        name="gpu_burn",
        kind="exec",
        binary="gpu_burn",
        env_keys=("GPU_BURN",),
        globs=(
            "/opt/**/gpu_burn",
            "/home/**/gpu-burn/gpu_burn",
            "/usr/local/bin/gpu_burn",
        ),
    ),
    "iperf3": ToolSpec(
        name="iperf3",
        kind="exec",
        binary="iperf3",
        env_keys=("IPERF3",),
        globs=("/usr/bin/iperf3", "/usr/local/bin/iperf3"),
    ),
}


@dataclass
class ResolveResult:
    name: str
    path: str  # binary path, or diag package dir for kind=diag_pkg
    binary: str  # absolute path to executable
    candidates: List[str] = field(default_factory=list)
    source: str = ""  # path|env|glob|walk|which
    smoked: bool = False


class ToolResolveError(Exception):
    pass


def _is_exec(path: str) -> bool:
    return bool(path) and os.path.isfile(path) and os.access(path, os.X_OK)


def _expand_globs(patterns: Sequence[str]) -> List[str]:
    out: List[str] = []
    for pat in patterns:
        try:
            out.extend(glob.glob(pat, recursive=True))
        except Exception:
            continue
    # de-dupe preserve order
    seen = set()
    uniq = []
    for p in out:
        ap = os.path.abspath(p)
        if ap not in seen:
            seen.add(ap)
            uniq.append(ap)
    return uniq


def _score_diag_pkg(path: str) -> int:
    """Higher is better. Prefer /home/diagnostics_release_* with newer date."""
    if not _is_exec(os.path.join(path, "diagnostics")):
        return -1
    name = os.path.basename(path.rstrip("/"))
    if "diagnostics" not in name:
        return -1
    m = re.search(r"(20\d{6})", name)
    date = int(m.group(1)) if m else 0
    score = date
    if name.startswith("diagnostics_release"):
        score += 10_000_000
    if path.startswith("/home/"):
        score += 1_000_000
    return score


def _score_exec(path: str) -> int:
    if not _is_exec(path):
        return -1
    score = 100
    if "/build/" in path or path.endswith("/build"):
        score += 40
    # prefer shallower under /opt then /home
    if path.startswith("/opt/"):
        score += 30
    elif path.startswith("/home/"):
        score += 20
    score -= path.count("/") 
    return score


def _score_dir_with(path: str, child: str) -> int:
    """Score a directory that must contain an executable ``child`` (e.g. nccl_home)."""
    if not path or not os.path.isdir(path):
        return -1
    binary = os.path.join(path, child or "")
    if not _is_exec(binary):
        return -1
    # Prefer scoring the child binary path shape (build/, /opt, …).
    return _score_exec(binary)


def _pick_unique(cands: List[str], score_fn, allow_ambiguous: bool) -> Tuple[Optional[str], List[str]]:
    scored = []
    for c in cands:
        s = score_fn(c)
        if s is None or s < 0:
            continue
        scored.append((s, c))
    if not scored:
        return None, []
    scored.sort(key=lambda x: (-x[0], x[1]))
    best_score = scored[0][0]
    tops = [c for s, c in scored if s == best_score]
    if len(tops) == 1 or allow_ambiguous:
        return tops[0], [c for _, c in scored]
    return None, [c for _, c in scored]


def _fs_root_extra_dirs(max_depth: int = 8) -> List[str]:
    """Top-level dirs under ``/`` that are not the usual package roots.

    Labs sometimes unpack tools as ``/cuda-samples-…`` or ``/tools/…``.
    Skip system trees already covered (or unsafe/huge) elsewhere.
    """
    skip_top = {
        "opt", "usr", "home", "root", "tmp", "proc", "sys", "dev", "run", "var",
        "boot", "bin", "sbin", "lib", "lib32", "lib64", "libx32", "media", "mnt",
        "snap", "lost+found", "cdrom", "etc", "srv",
    }
    out: List[str] = []
    try:
        for name in sorted(os.listdir("/")):
            if name in skip_top or name.startswith("."):
                continue
            path = os.path.join("/", name)
            if os.path.isdir(path):
                out.append(path)
    except OSError:
        pass
    return out


def _walk_named(binary: str, max_depth: int = 8) -> List[str]:
    """Limited walk. Depth 8 covers cuda-samples Samples/... under /opt or /."""
    roots = ["/opt", "/usr/local", "/home", "/root", "/tmp"]
    roots.extend(_fs_root_extra_dirs())
    skip = {".git", "proc", "sys", "dev", "node_modules", "__pycache__", ".cache"}
    found: List[str] = []
    # Bare ``/binary`` (rare but cheap to check).
    bare = os.path.join("/", binary)
    if _is_exec(bare):
        found.append(bare)
    for root in roots:
        if not os.path.isdir(root):
            continue
        base_depth = root.count(os.sep)
        for dirpath, dirnames, filenames in os.walk(root):
            if dirpath.count(os.sep) - base_depth >= max_depth:
                dirnames[:] = []
                continue
            dirnames[:] = [d for d in dirnames if d not in skip and not d.startswith(".")]
            if binary in filenames:
                found.append(os.path.join(dirpath, binary))
            if len(found) >= 40:
                return found
    return found


def _smoke(binary: str, args: Sequence[str], timeout: float = 15.0) -> bool:
    if not args:
        return True
    try:
        p = subprocess.run(
            [binary, *list(args)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
        # --help often returns 0 or 1; --list for diagnostics returns 0
        return p.returncode in (0, 1)
    except Exception:
        return False


def get_spec(name: str) -> ToolSpec:
    key = (name or "").strip()
    if key in CATALOG:
        return CATALOG[key]
    # basename alias
    base = os.path.basename(key)
    if base in CATALOG:
        return CATALOG[base]
    raise ToolResolveError(
        "unknown tool %r; known: %s" % (name, ", ".join(sorted(set(s.name for s in CATALOG.values()))))
    )


def resolve_tool(
    name_or_path: str,
    *,
    allow_ambiguous: bool = False,
    do_smoke: bool = False,
    walk: bool = True,
) -> ResolveResult:
    """Resolve a tool name or path to an absolute binary / diag package dir."""
    text = (name_or_path or "").strip()
    if not text:
        raise ToolResolveError("empty tool name")

    # Absolute / relative existing path (binary or diag dir or …/diagnostics)
    if os.sep in text or text.startswith(".") or text.startswith("~"):
        path = os.path.abspath(os.path.expanduser(text))
        if os.path.isdir(path) and _is_exec(os.path.join(path, "diagnostics")):
            return ResolveResult(
                name="diagnostics", path=path,
                binary=os.path.join(path, "diagnostics"),
                source="path",
            )
        if _is_exec(path):
            return ResolveResult(
                name=os.path.basename(path), path=path, binary=path, source="path",
            )
        if path.rstrip("/").endswith("diagnostics") and _is_exec(path):
            return ResolveResult(
                name="diagnostics", path=os.path.dirname(path),
                binary=path, source="path",
            )
        raise ToolResolveError("path not executable: %s" % path)

    # Explicit package name (lab_config / --tool): only that package, never walk to another.
    pkg_exact = ""
    if text.startswith("diagnostics_") and text != "diagnostics":
        pkg_exact = text[:-4] if text.lower().endswith(".zip") else text
        for root in ("/home", "/opt", "/root"):
            d = os.path.join(root, pkg_exact)
            binary = os.path.join(d, "diagnostics")
            if _is_exec(binary):
                return ResolveResult(
                    name="diagnostics", path=d, binary=binary,
                    source="pkg_exact",
                )

    # diagnostics package name without path
    if text.startswith("diagnostics_") or text == "diagnostics":
        spec = CATALOG["diagnostics"]
    else:
        spec = get_spec(text)

    cands: List[str] = []
    source = ""

    # env
    for key in spec.env_keys:
        val = (os.environ.get(key) or "").strip()
        if not val:
            continue
        val = os.path.abspath(os.path.expanduser(val))
        if spec.kind == "diag_pkg":
            if _is_exec(val):
                cands.append(os.path.dirname(val))
            elif os.path.isdir(val):
                cands.append(val)
        elif spec.kind == "dir_with":
            if os.path.isdir(val):
                cands.append(val)
            elif _is_exec(val):
                cands.append(os.path.dirname(val))
        else:
            if os.path.isdir(val) and _is_exec(os.path.join(val, spec.binary)):
                cands.append(os.path.join(val, spec.binary))
            elif _is_exec(val):
                cands.append(val)
        if cands:
            source = "env:%s" % key
            break

    # which
    if not cands and spec.kind == "exec":
        w = shutil.which(spec.binary)
        if w and _is_exec(w):
            cands.append(os.path.abspath(w))
            source = "which"

    # Basename walk first (layout-agnostic). Catalog globs are only a fast hint
    # if walk finds nothing — do not require maintaining build/ vs non-build paths.
    if not cands and walk and not pkg_exact:
        walked = _walk_named(spec.binary if spec.kind != "dir_with" else (spec.child or spec.binary))
        if spec.kind in ("diag_pkg", "dir_with"):
            cands = [os.path.dirname(w) for w in walked]
        else:
            cands = walked
        if cands:
            source = "walk"

    if not cands:
        hits = _expand_globs(spec.globs)
        if spec.kind == "diag_pkg":
            cands = [os.path.dirname(h) if h.endswith("/diagnostics") or os.path.basename(h) == "diagnostics" else h for h in hits]
            cands = [c for c in cands if os.path.isdir(c)]
        elif spec.kind == "dir_with":
            cands = [h if os.path.isdir(h) else os.path.dirname(h) for h in hits]
        else:
            cands = hits
        if cands:
            source = "glob"

    if pkg_exact:
        matched = [
            c for c in cands
            if os.path.basename(str(c).rstrip("/")) == pkg_exact
        ]
        if matched:
            cands = matched
            source = (source + "+pkg_exact") if source else "pkg_exact"
        else:
            raise ToolResolveError(
                "explicit diagnostics package not found: %s "
                "(from lab_config diagnostics_tools or --tool). "
                "Upload that zip / install under /home/%s, or pass a DUT absolute path."
                % (pkg_exact, pkg_exact)
            )

    # for exec score on file; diag_pkg / dir_with score on directory
    if spec.kind == "exec":
        pick, all_c = _pick_unique(cands, _score_exec, allow_ambiguous)
    elif spec.kind == "dir_with":
        child = spec.child or spec.binary
        pick, all_c = _pick_unique(
            cands, lambda p: _score_dir_with(p, child), allow_ambiguous,
        )
    else:
        pick, all_c = _pick_unique(cands, _score_diag_pkg, allow_ambiguous)

    if not pick:
        if all_c:
            raise ToolResolveError(
                "ambiguous %s (%s candidates); pass absolute path or set env. candidates:\n  %s"
                % (spec.name, len(all_c), "\n  ".join(all_c[:12]))
            )
        raise ToolResolveError("tool not found: %s" % spec.name)

    if spec.kind == "diag_pkg":
        binary = os.path.join(pick, "diagnostics")
        if not _is_exec(binary):
            raise ToolResolveError("diagnostics binary missing under %s" % pick)
        path = pick
    elif spec.kind == "dir_with":
        binary = os.path.join(pick, spec.child or spec.binary)
        if not _is_exec(binary):
            raise ToolResolveError("%s missing under %s" % (spec.child or spec.binary, pick))
        path = pick
    else:
        binary = pick
        path = pick
        if not _is_exec(binary):
            raise ToolResolveError("not executable: %s" % binary)

    smoked = False
    if do_smoke and spec.smoke_args:
        smoked = _smoke(binary, spec.smoke_args)
        if not smoked:
            raise ToolResolveError("smoke failed for %s (%s %s)" % (spec.name, binary, " ".join(spec.smoke_args)))

    return ResolveResult(
        name=spec.name, path=path, binary=binary,
        candidates=all_c, source=source or "unknown", smoked=smoked,
    )


def resolve_diagnostics(name_or_path: str = "", *, do_smoke: bool = False) -> ResolveResult:
    """Convenience: diagnostics package dir + binary.

    Honors explicit user config: package name (lab_config / --tool) or path.
    Never silently substitutes a newer/other package via walk.
    """
    text = (name_or_path or "").strip() or "diagnostics"
    return resolve_tool(text if text != "diagnostics" else "diagnostics", do_smoke=do_smoke)


def resolve_many(names: Sequence[str], **kwargs) -> Dict[str, ResolveResult]:
    out: Dict[str, ResolveResult] = {}
    errors = []
    for n in names:
        try:
            out[n] = resolve_tool(n, **kwargs)
        except ToolResolveError as e:
            errors.append(str(e))
    if errors:
        raise ToolResolveError("; ".join(errors))
    return out


def _is_env_assignment(token: str) -> bool:
    if not token or "=" not in token or token.startswith("-"):
        return False
    key, _val = token.split("=", 1)
    if not key or key[0].isdigit():
        return False
    return all(c.isalnum() or c == "_" for c in key)


def split_cmd_prog(cmd: str) -> Tuple[List[str], int]:
    """Parse cmdline → (tokens, index_of_program).

    Skips leading ``env`` and ``KEY=VAL`` assignments. Returns ``([], -1)``
    when there is no program token.
    """
    import shlex

    text = (cmd or "").strip()
    if not text:
        return [], -1
    try:
        tokens = shlex.split(text)
    except ValueError:
        tokens = text.split()
    if not tokens:
        return [], -1
    i = 0
    if os.path.basename(tokens[0]) == "env":
        i = 1
    while i < len(tokens) and _is_env_assignment(tokens[i]):
        i += 1
    if i >= len(tokens):
        return tokens, -1
    return tokens, i


def join_cmd_tokens(tokens: Sequence[str]) -> str:
    import shlex
    return shlex.join(list(tokens))


def globs_for_basename(basename: str) -> List[str]:
    """Catalog search globs for a binary basename (empty if unknown)."""
    base = (basename or "").strip()
    if not base:
        return []
    if base in CATALOG:
        return list(CATALOG[base].globs)
    for spec in CATALOG.values():
        if spec.binary == base:
            return list(spec.globs)
    return []


def _is_concrete_abs_path(path: str) -> bool:
    """True for absolute paths with no unresolved shell glob metacharacters."""
    if not path or not path.startswith("/"):
        return False
    # Reject unexpanded globs / brace patterns left by a failed remote expand.
    return not any(ch in path for ch in "*?[")


def _score_path_hint(path: str) -> int:
    """Score by path shape only (no local stat). For remote candidate lists."""
    if not _is_concrete_abs_path(path):
        return -1
    score = 100
    if "/build/" in path:
        score += 40
    if path.startswith("/opt/"):
        score += 30
    elif path.startswith("/home/"):
        score += 20
    elif path.startswith("/usr/"):
        score += 15
    score -= path.count("/")
    return score


def pick_exec_candidate(
    candidates: Sequence[str],
    *,
    allow_ambiguous: bool = False,
    remote: bool = False,
) -> Tuple[Optional[str], List[str]]:
    """Score paths; return (best|None, all_scored).

    ``remote=True`` skips local ``os.access`` (candidates are DUT paths).
    """
    score_fn = _score_path_hint if remote else _score_exec
    return _pick_unique(list(candidates or []), score_fn, allow_ambiguous)


def resolve_cmd_line(
    cmd: str,
    *,
    walk: bool = True,
    repair_missing_path: bool = True,
) -> str:
    """Expand the first program token in a command line to an absolute path.

    Supports leading ``KEY=VAL`` / ``env KEY=VAL`` prefixes. Short names go
    through ``resolve_tool``. When ``repair_missing_path`` is set, a broken
    absolute/relative path is re-resolved by basename (args kept).
    """
    text = (cmd or "").strip()
    if not text:
        return text
    tokens, i = split_cmd_prog(text)
    if i < 0:
        return text

    prog = tokens[i]
    path_like = os.path.isabs(prog) or os.sep in prog or prog.startswith(".")
    if path_like:
        expanded = os.path.abspath(os.path.expanduser(prog))
        if os.path.isfile(expanded):
            if expanded != prog:
                tokens[i] = expanded
                return join_cmd_tokens(tokens)
            return text
        if not repair_missing_path:
            return text
        # Broken path → fall through and search by basename
        search_key = os.path.basename(prog.rstrip("/"))
    else:
        search_key = prog if prog in CATALOG else os.path.basename(prog)

    try:
        if search_key in CATALOG or prog in CATALOG:
            rr = resolve_tool(
                prog if prog in CATALOG else search_key,
                walk=walk,
            )
            tokens[i] = rr.binary
            return join_cmd_tokens(tokens)
        w = shutil.which(search_key)
        if w:
            tokens[i] = os.path.abspath(w)
            return join_cmd_tokens(tokens)
        if walk and search_key:
            cands = _walk_named(search_key)
            best, all_c = pick_exec_candidate(cands, allow_ambiguous=False)
            if best:
                tokens[i] = best
                return join_cmd_tokens(tokens)
            if all_c:
                raise ToolResolveError(
                    "ambiguous %r candidates: %s" % (search_key, ", ".join(all_c[:8]))
                )
    except ToolResolveError as e:
        # Ambiguous is hard-fail; other misses keep original line (caller validates).
        if "ambiguous" in str(e).lower():
            raise
        return text
    return text


def expand_tool_field(value: str, *, prefer: str = "path") -> str:
    """Expand a config field that is either a path or a short tool name.

    prefer:
      - ``path``: return package/dir path (diag_home / nccl_home)
      - ``binary``: return executable path
    """
    text = (value or "").strip()
    if not text:
        return ""
    if os.path.isabs(text) or os.sep in text or text.startswith("~") or text.startswith("."):
        return os.path.abspath(os.path.expanduser(text))
    rr = resolve_tool(text)
    return rr.path if prefer == "path" else rr.binary
