# -*- coding: utf-8 -*-
"""Helpers for controller → DUT deploy (local/remote parity).

Avoid controller-only paths / missing Python packages on DUT.
"""
from __future__ import annotations

import os
from typing import List, Optional, Sequence, Tuple


def rewrite_crosslink_argv(
    argv: Optional[Sequence[str]],
    remote_json_path: str,
) -> Tuple[List[str], Optional[str]]:
    """If ``--crosslink`` points to a local file, retarget to ``remote_json_path``.

    Returns ``(new_argv, local_path_to_upload_or_None)``.
    ``auto`` / six-ints / already-remote paths are left unchanged.
    """
    out: List[str] = []
    upload: Optional[str] = None
    args = list(argv or [])
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--crosslink" and i + 1 < len(args):
            spec = str(args[i + 1] or "").strip()
            if spec and os.path.isfile(spec):
                upload = os.path.abspath(spec)
                out.extend(["--crosslink", remote_json_path])
            else:
                out.extend(["--crosslink", args[i + 1]])
            i += 2
            continue
        if tok.startswith("--crosslink="):
            spec = tok.split("=", 1)[1].strip()
            if spec and os.path.isfile(spec):
                upload = os.path.abspath(spec)
                out.append("--crosslink=%s" % remote_json_path)
            else:
                out.append(tok)
            i += 1
            continue
        out.append(tok)
        i += 1
    return out, upload
